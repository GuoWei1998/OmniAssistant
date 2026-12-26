"""CLI-capable planning phases share a Run and never turn model intent into approval."""

import asyncio
from types import SimpleNamespace

import pytest
from helpers import Approval, FakeProvider, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.plan_review import PlanReviewDecision
from omniassistant.contracts.requests import ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def read():
    return response(call("read_file", {"path": "input.txt"}))


def exit_plan(text="Create result.txt containing verified"):
    return response(call("ExitPlanMode", {"plan": text}))


def write():
    return response(call("write_file", {"path": "result.txt", "content": "verified"}))


def setup(
    tmp_path, responses, decisions, *, mode="plan", permissions=None, approval=None, timeout=300
):
    (tmp_path / "input.txt").write_text("original")
    provider, session = FakeProvider(*responses), Session(tmp_path)
    reviewed, events = [], []
    choices = iter(decisions)

    class Reviewer:
        async def review(self, request):
            reviewed.append(request)
            choice = next(choices)
            if callable(choice):
                choice = choice(request)
            return choice

    engine = build_engine(
        provider,
        coding_tools(),
        approval or Approval(),
        plan_reviewer=Reviewer(),
        permissions=permissions,
        include_global_instructions=False,
        observer=events.append,
        approval_timeout_s=timeout,
        plan_review_timeout_s=timeout,
    )
    return (
        engine,
        session,
        provider,
        reviewed,
        events,
        TaskIntent("Change the fixture", RunConfig(), mode=mode),
    )


def run(parts):
    engine, session, _, _, _, intent = parts
    return asyncio.run(engine.submit(session, intent))


def test_enter_review_execute_in_one_run_with_fresh_tools_and_workspace(tmp_path):
    approval = Approval()
    parts = setup(
        tmp_path,
        [response(call("EnterPlanMode", {})), read(), exit_plan(), write(), response(text="done")],
        [PlanReviewDecision("approve")],
        mode="execute",
        approval=approval,
    )
    result = run(parts)
    engine, session, provider, reviewed, events, _ = parts
    assert result.status == "completed", result.error
    assert session.run_sequence == 1 and len(reviewed) == 1 and len(approval.requests) == 1
    plan = engine.get_plan(session)
    assert plan.source_run_id == plan.execution_run_id == result.run_id
    assert plan.execution_revision == plan.context_revision == 1
    assert (tmp_path / "result.txt").read_text() == "verified"
    schemas = [set(t.name for t in request.tools) for request in provider.requests]
    assert "EnterPlanMode" in schemas[0] and "ExitPlanMode" not in schemas[0]
    assert schemas[1] == {"read_file", "search_code", "ExitPlanMode"}
    assert "write_file" in schemas[3] and "ExitPlanMode" not in schemas[3]
    assert "ExitPlanMode" in provider.requests[1].messages[0].content
    assert session.control_state.mode == "execute"
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert restored.control_state.mode == "execute" and not restored.interrupted
    assert engine.get_plan(restored).execution_run_id == result.run_id
    started = [e for e in events if e["type"] == "run.started"]
    assert len(started) == 1


@pytest.mark.parametrize(
    "control,initial", [("EnterPlanMode", "execute"), ("ExitPlanMode", "plan")]
)
def test_transition_ends_batch_and_requires_a_new_request_to_write(tmp_path, control, initial):
    # A write after either control must be denied, even when Exit is then approved.
    args = {} if control == "EnterPlanMode" else {"plan": "Create result.txt"}
    responses = ([read()] if initial == "plan" else []) + [
        response(
            call(control, args, "control"),
            call("write_file", {"path": "forbidden.txt", "content": "no"}, "tail"),
        ),
        response(text="No further actions"),
    ]
    parts = setup(tmp_path, responses, [PlanReviewDecision("approve")], mode=initial)
    result = run(parts)
    assert result.status == "completed", result.error
    assert not (tmp_path / "forbidden.txt").exists()
    history = parts[1].history
    assert any(m.role == "tool" and '"control_boundary"' in m.content for m in history)
    calls = {c.call_id for m in history for c in m.tool_calls}
    results = {m.tool_call_id for m in history if m.role == "tool"}
    assert calls == results


def test_feedback_regenerates_version_and_does_not_write_before_approval(tmp_path):
    parts = setup(
        tmp_path,
        [
            read(),
            exit_plan("First plan"),
            read(),
            exit_plan("Updated plan"),
            write(),
            response(text="done"),
        ],
        [PlanReviewDecision("revise", "Preserve input.txt"), PlanReviewDecision("approve")],
    )
    result = run(parts)
    assert result.status == "completed", result.error
    engine, session, provider, reviewed, _, _ = parts
    assert [r.plan.version for r in reviewed] == [1, 2]
    assert session.plans[(reviewed[0].plan.plan_id, 1)].status == "rejected"
    assert engine.get_plan(session).version == 2
    assert any("Preserve input.txt" in m.content for m in provider.requests[2].messages)
    assert session.run_sequence == 1


@pytest.mark.parametrize(
    "decision,reason",
    [
        (PlanReviewDecision("cancel"), "user_cancelled"),
        (True, "plan_review_invalid"),
        (False, "plan_review_invalid"),
    ],
)
def test_no_explicit_plan_approval_never_executes(tmp_path, decision, reason):
    approval = Approval(True)  # Automatic tool approval must not approve the plan.
    parts = setup(tmp_path, [read(), exit_plan(), write()], [decision], approval=approval)
    result = run(parts)
    assert result.stop_reason == reason, result.error
    assert not (tmp_path / "result.txt").exists() and not approval.requests
    assert parts[0].get_plan(parts[1]).status == "invalidated"
    assert parts[1].control_state.mode == "plan"


@pytest.mark.parametrize(
    "change,reason",
    [
        ("file", "input_file_changed"),
        ("instructions", "instructions_changed"),
        ("policy", "permissions_changed"),
    ],
)
def test_review_changes_invalidate_the_frozen_plan(tmp_path, change, reason):
    parts = None

    def decide(request):
        if change == "file":
            (tmp_path / "input.txt").write_text("external")
        elif change == "instructions":
            (tmp_path / "AGENTS.md").write_text("New instructions")
        else:
            parts[0].permissions.replace_rules(host_rules=(PermissionRule("write_file", "deny"),))
        return PlanReviewDecision("approve")

    parts = setup(tmp_path, [read(), exit_plan(), write()], [decide])
    result = run(parts)
    assert result.stop_reason == "plan_stale" and reason in result.error
    assert not (tmp_path / "result.txt").exists()


def test_cancel_while_reviewing_settles_history_and_restores_read_only(tmp_path):
    parts = setup(tmp_path, [read(), exit_plan(), write()], [])
    engine, session, _, _, _, intent = parts

    async def scenario():
        waiting = asyncio.Event()

        async def review(request):
            waiting.set()
            await asyncio.Event().wait()

        engine.plan_reviewer = SimpleNamespace(review=review)
        task = asyncio.create_task(engine.submit(session, intent))
        await waiting.wait()
        assert session.control_state.phase == "awaiting_plan_approval"
        assert engine.cancel(engine._active[0])
        return await task

    result = asyncio.run(scenario())
    assert result.status == "cancelled" and session.usable
    assert engine.get_plan(session).status == "invalidated"
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert restored.control_state.phase == "planning" and not restored.interrupted
    assert not (tmp_path / "result.txt").exists()


def test_review_timeout_and_failure_never_grant_execution(tmp_path):
    parts = setup(tmp_path, [read(), exit_plan(), write()], [], timeout=0.01)

    async def review(request):
        await asyncio.sleep(1)
        return PlanReviewDecision("approve")

    parts[0].plan_reviewer = SimpleNamespace(review=review)
    result = run(parts)
    assert result.stop_reason == "plan_review_timeout" and not (tmp_path / "result.txt").exists()


def test_host_can_disable_both_control_tools(tmp_path):
    provider = FakeProvider(response(call("EnterPlanMode", {})), response(text="done"))
    engine = build_engine(provider, coding_tools(), Approval(), include_global_instructions=False)
    result = asyncio.run(engine.submit(Session(tmp_path), TaskIntent("Try control", RunConfig())))
    assert result.status == "completed"
    assert all("EnterPlanMode" not in {s.name for s in r.tools} for r in provider.requests)
    assert '"unknown_tool"' in provider.requests[-1].messages[-1].content


def test_control_permission_denial_prevents_transition(tmp_path):
    from omniassistant.permissions.service import PermissionService

    policy = PermissionService(host_rules=(PermissionRule("EnterPlanMode", "deny"),))
    parts = setup(
        tmp_path,
        [response(call("EnterPlanMode", {})), response(text="done")],
        [],
        mode="execute",
        permissions=policy,
    )
    result = run(parts)
    assert result.status == "completed" and parts[1].control_state.mode == "execute"
    assert not parts[3] and not (tmp_path / "result.txt").exists()


def test_plain_plan_answer_preserves_legacy_confirmation(tmp_path):
    parts = setup(
        tmp_path, [read(), response(text="Create result.txt"), write(), response(text="done")], []
    )
    planned = run(parts)
    engine, session, _, _, _, _ = parts
    assert planned.plan_status == "pending"
    result = asyncio.run(engine.confirm_plan(session, ConfirmPlanIntent(planned.plan, RunConfig())))
    assert result.status == "completed", result.error
    assert result.run_id != planned.run_id and session.control_state.mode == "execute"


def test_first_mutation_revalidates_after_tool_approval(tmp_path):
    approval = Approval(on_request=lambda _: (tmp_path / "input.txt").write_text("changed"))
    parts = setup(
        tmp_path, [read(), exit_plan(), write()], [PlanReviewDecision("approve")], approval=approval
    )
    result = run(parts)
    assert result.stop_reason == "plan_stale" and "input_file_changed" in result.error
    assert not (tmp_path / "result.txt").exists()


def test_crash_after_approval_does_not_restore_execution_authority(tmp_path):
    from dataclasses import replace

    parts = setup(
        tmp_path, [read(), exit_plan(), response(text="done")], [PlanReviewDecision("approve")]
    )
    result = run(parts)
    engine, session, _, _, _, _ = parts
    store = JournalRepository(tmp_path / ".omniassistant/sessions")
    path = store.path(session.session_id)
    lines = path.read_text().splitlines(True)
    assert '"finished"' in lines[-1]
    path.write_text("".join(lines[:-1]))  # Simulate the missing completion commit.
    restored = store.load(tmp_path, session.session_id)
    assert restored.interrupted
    provider = FakeProvider(response(text="Must replan before editing"))
    engine.provider = provider
    engine.gateway.provider = provider
    next_result = asyncio.run(engine.submit(restored, replace(parts[-1], mode="execute")))
    assert next_result.status == "completed", next_result.error
    assert restored.control_state.mode == "plan"
    assert restored.plans[(result.plan.plan_id, result.plan.version)].status == "invalidated"
    assert all(t.name != "write_file" for t in provider.requests[0].tools)


@pytest.mark.parametrize("body", [" ", "中" * 50000])
def test_invalid_plan_body_is_a_tool_error_not_session_corruption(tmp_path, body):
    parts = setup(tmp_path, [exit_plan(body), response(text="read-only answer")], [])
    result = run(parts)
    assert result.status == "completed" and parts[1].usable
    assert not parts[3]


def test_cli_reviews_plan_and_executes_without_second_run(tmp_path, monkeypatch, capsys):
    from omniassistant.entrypoints import cli

    (tmp_path / "input.txt").write_text("original")

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(read(), exit_plan(), write(), response(text="verified"))
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *args, **kwargs: provider)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    answers = iter(["a", "y"])

    async def readline(prompt):
        return next(answers)

    monkeypatch.setattr(cli, "read_line", readline)
    monkeypatch.setenv("OMNIASSISTANT_API_KEY", "fixture")
    args = cli.parser().parse_args(
        [
            "--execution",
            "local",
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
            "--mode",
            "plan",
            "Plan then change",
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 0
    output = capsys.readouterr()
    assert "Plan:" in output.err and "verified" in output.out
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(tmp_path, "last")
    assert restored.run_sequence == 1 and restored.control_state.mode == "execute"
    assert (tmp_path / "result.txt").read_text() == "verified"


def test_review_service_failure_is_safe_and_resumable(tmp_path):
    parts = setup(tmp_path, [read(), exit_plan(), write()], [])

    async def review(request):
        raise RuntimeError("private service detail")

    parts[0].plan_reviewer = SimpleNamespace(review=review)
    result = run(parts)
    assert result.stop_reason == "plan_review_unavailable"
    assert "private service detail" not in result.error
    assert parts[1].control_state.phase == "planning"
    assert not (tmp_path / "result.txt").exists()


def test_search_skips_large_files_but_revalidates_exclusions(tmp_path):
    from omniassistant.services.workspace.local import LocalWorkspace
    from omniassistant.services.workspace.plan_inputs import PlanningWorkspace, verify_inputs

    (tmp_path / "large.txt").write_bytes(b"x" * 2048)
    workspace = PlanningWorkspace(LocalWorkspace(tmp_path))

    async def scenario():
        await workspace.files(".")
        from omniassistant.errors import ToolError

        with pytest.raises(ToolError, match="exceeds"):
            await workspace.search_read("large.txt", 1024)
        evidence = workspace.evidence()
        assert evidence.error is None
        assert await verify_inputs(workspace._workspace, evidence) is None
        (tmp_path / "large.txt").write_text("now searchable")
        assert await verify_inputs(workspace._workspace, evidence) == "input_exclusion_changed"

    asyncio.run(scenario())


def test_manual_exit_abandons_plan_and_allows_new_execute_input(tmp_path):
    parts = setup(tmp_path, [read(), response(text="Pending plan"), response(text="new task")], [])
    result = run(parts)
    engine, session, provider, _, _, _ = parts
    assert result.plan_status == "pending"
    engine.set_mode(session, "execute")
    old = engine.get_plan(session)
    assert old.status == "invalidated" and old.reason == "user_exited_plan"
    assert old.execution_run_id is None
    result = asyncio.run(engine.submit(session, TaskIntent("An independent question", RunConfig())))
    assert result.status == "completed", result.error
    assert provider.requests[-1].messages[-1].content == "An independent question"
    assert not (tmp_path / "result.txt").exists()


def test_cli_plan_command_toggles_and_restores_without_model(tmp_path, monkeypatch, capsys):
    from omniassistant.entrypoints import cli

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider()
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: provider)
    monkeypatch.setenv("OMNIASSISTANT_API_KEY", "fixture")
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    commands = iter(["/plan", "/plan", "/exit-plan", "/status", "/exit"])

    async def readline(prompt):
        return next(commands)

    monkeypatch.setattr(cli, "read_line", readline)
    args = cli.parser().parse_args(
        [
            "--execution",
            "local",
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 0
    text = capsys.readouterr().err
    assert "Plan mode enabled" in text and "No plan yet" in text
    assert '"next_mode": "execute"' in text and not provider.requests
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(tmp_path, "last")
    assert restored.control_state.mode == "execute" and restored.run_sequence == 0


def test_exit_plan_rejects_arguments():
    from omniassistant.commands.dispatcher import dispatch

    with pytest.raises(ValueError, match="takes no arguments"):
        dispatch("/exit-plan execute now", RunConfig())


def test_incomplete_plan_is_reviewable_but_cannot_authorize_execution(tmp_path):
    from omniassistant.services.workspace.local import LocalWorkspace

    class Truncated(LocalWorkspace):
        async def files(self, path):
            names, _ = await super().files(path)
            return names, True

    parts = setup(
        tmp_path,
        [
            response(call("search_code", {"pattern": "original"})),
            exit_plan(),
            response(text="Need a narrower scope"),
        ],
        [PlanReviewDecision("approve")],
    )
    parts[0].execution_factory = lambda session, events: Truncated(tmp_path)
    result = run(parts)
    assert result.status == "completed", result.error
    assert len(parts[3]) == 1
    assert parts[3][0].plan.reason == "input_listing_incomplete"
    assert parts[3][0].plan.execution_run_id is None
    assert parts[1].control_state.mode == "plan"
    assert not (tmp_path / "result.txt").exists()
    messages = [m.content for m in parts[2].requests[-1].messages]
    assert any("Execution blocked" in text for text in messages)
    assert any("enumeration_incomplete" in text for text in messages)


def test_cli_plan_review_has_no_tool_approval_deadline(tmp_path, monkeypatch):
    from test_plan_confirmation import setup_plan

    from omniassistant.contracts.plan_review import PlanReviewRequest
    from omniassistant.entrypoints import cli

    engine, session, _, _, _ = setup_plan(tmp_path)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)

    async def read_line(prompt):
        await asyncio.sleep(0.03)
        return "a"

    monkeypatch.setattr(cli, "read_line", read_line)
    decision = asyncio.run(
        cli.TerminalPlanReview().review(PlanReviewRequest(engine.get_plan(session), "review-only"))
    )
    assert decision.action == "approve"


def test_read_directory_returns_clear_tool_error(tmp_path):
    from omniassistant.errors import ToolError
    from omniassistant.services.workspace.local import LocalWorkspace

    with pytest.raises(ToolError, match="directory.*search_code") as error:
        asyncio.run(LocalWorkspace(tmp_path).read(".", 1024))
    assert error.value.code == "not_regular"


def test_unlimited_review_is_independent_of_tool_approval_timeout(tmp_path):
    parts = setup(tmp_path, [read(), exit_plan(), response(text="done")], [], timeout=0.01)
    engine = parts[0]
    engine.plan_review_timeout_s = None  # CLI wiring; tool approval remains 0.01 seconds.

    async def review(request):
        await asyncio.sleep(0.04)
        return PlanReviewDecision("approve")

    engine.plan_reviewer = SimpleNamespace(review=review)
    result = run(parts)
    assert result.status == "completed", result.error
    assert engine.approval_timeout_s == 0.01
