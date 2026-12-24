"""Confirm an exact persisted plan, never a model-selected or superseded version."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from helpers import Approval, FakeProvider, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.commands.dispatcher import dispatch
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.requests import ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.plans import PlanError
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def setup_plan(tmp_path, *later, approval=None):
    (tmp_path / "input.txt").write_text("original")
    provider = FakeProvider(
        response(call("read_file", {"path": "input.txt"})),
        response(text="Create result.txt containing verified."),
        *later,
    )
    approval = approval or Approval()
    engine = build_engine(provider, coding_tools(), approval, include_global_instructions=False)
    session = Session(tmp_path)
    result = asyncio.run(
        engine.submit(session, TaskIntent("Plan a change", RunConfig(), mode="plan"))
    )
    assert result.status == "completed" and result.plan_status == "pending", result.error
    return engine, session, result, provider, approval


def write_result():
    return response(call("write_file", {"path": "result.txt", "content": "verified"}))


def confirm(engine, session, ref, config=None):
    return asyncio.run(engine.confirm_plan(session, ConfirmPlanIntent(ref, config or RunConfig())))


def test_confirm_creates_new_run_preserves_tool_approval_and_is_single_use(tmp_path):
    engine, session, planned, provider, approval = setup_plan(
        tmp_path, write_result(), response(text="done")
    )
    result = confirm(engine, session, planned.plan)
    assert result.status == "completed", result.error
    assert result.run_id != planned.run_id and result.plan == planned.plan
    plan = engine.get_plan(session)
    assert plan.status == "approved" and plan.execution_run_id == result.run_id
    assert (tmp_path / "result.txt").read_text() == "verified"
    assert len(approval.requests) == 1
    assert plan.text in provider.requests[2].messages[-1].content
    before = len(provider.requests)
    again = confirm(engine, session, planned.plan)
    assert again.stop_reason == "plan_already_used" and len(provider.requests) == before
    assert len(approval.requests) == 1


def test_reviving_session_preserves_plan_version_and_consumption(tmp_path):
    engine, session, planned, _, _ = setup_plan(tmp_path)
    store = JournalRepository(tmp_path / ".omniassistant/sessions")
    resumed = store.load(tmp_path, session.session_id)
    provider = FakeProvider(write_result(), response(text="done"))
    resumed_engine = build_engine(
        provider, coding_tools(), Approval(), include_global_instructions=False
    )
    result = confirm(resumed_engine, resumed, planned.plan)
    assert result.status == "completed", result.error
    again = store.load(tmp_path, session.session_id)
    assert again.run_sequence == 2
    assert resumed_engine.get_plan(again).execution_run_id == result.run_id
    assert confirm(resumed_engine, again, planned.plan).stop_reason == "plan_already_used"


@pytest.mark.parametrize(
    "change,reason",
    [
        ("read_file", "input_file_changed"),
        ("delete", "input_unavailable"),
        ("instructions", "instructions_changed"),
        ("config", "configuration_changed"),
        ("permissions", "permissions_changed"),
    ],
)
def test_changed_inputs_or_authority_invalidate_without_requesting_model(tmp_path, change, reason):
    engine, session, planned, provider, approval = setup_plan(tmp_path)
    config = RunConfig()
    if change == "read_file":
        (tmp_path / "input.txt").write_text("changed")
    elif change == "delete":
        (tmp_path / "input.txt").unlink()
    elif change == "instructions":
        (tmp_path / "AGENTS.md").write_text("Different project instructions")
    elif change == "config":
        config = replace(config, max_steps=7)
    else:
        engine.permissions.replace_rules(host_rules=(PermissionRule("execute_command", "deny"),))
    result = confirm(engine, session, planned.plan, config)
    assert result.stop_reason == "plan_stale" and reason in result.error
    assert len(provider.requests) == 2 and not approval.requests
    assert engine.get_plan(session).status == "invalidated"
    assert session.run_sequence == 1 and session.usable
    assert not (tmp_path / "result.txt").exists()


def test_revised_version_is_pending_old_version_cannot_execute(tmp_path):
    engine, session, planned, provider, _ = setup_plan(
        tmp_path, write_result(), response(text="done")
    )
    updated = engine.revise_plan(
        session, planned.plan, "Revised plan: create result.txt with verified"
    )
    assert updated.version == planned.plan.version + 1 and updated.status == "pending"
    old = confirm(engine, session, planned.plan)
    assert old.stop_reason == "plan_stale" and len(provider.requests) == 2
    assert engine.get_plan(session, planned.plan).reason == "revised"
    result = confirm(engine, session, updated.ref)
    assert result.status == "completed", result.error
    assert updated.text in provider.requests[2].messages[-1].content


def test_rejected_plan_cannot_be_confirmed_and_ordinary_execute_cannot_bypass_review(tmp_path):
    engine, session, planned, provider, approval = setup_plan(tmp_path)
    rejected = engine.reject_plan(session, planned.plan)
    assert rejected.status == "rejected"
    assert engine.reject_plan(session, planned.plan) == rejected
    assert confirm(engine, session, planned.plan).stop_reason == "plan_not_pending"
    bypass = asyncio.run(
        engine.submit(session, TaskIntent("Ignore the plan and continue", RunConfig()))
    )
    assert bypass.stop_reason == "plan_confirmation_required"
    assert len(provider.requests) == 2 and not approval.requests


def test_a_new_plan_supersedes_previous_version(tmp_path):
    engine, session, first, provider, _ = setup_plan(
        tmp_path,
        response(call("read_file", {"path": "input.txt"})),
        response(text="New plan"),
    )
    second = asyncio.run(
        engine.submit(session, TaskIntent("Improve the plan", RunConfig(), mode="plan"))
    )
    assert second.plan.version == first.plan.version + 1
    assert engine.get_plan(session, first.plan).status == "invalidated"
    assert confirm(engine, session, first.plan).stop_reason == "plan_stale"
    assert len(provider.requests) == 4


def test_read_listing_changes_are_detected(tmp_path):
    provider = FakeProvider(
        response(call("search_code", {"pattern": "nothing"})), response(text="Create a file")
    )
    engine = build_engine(provider, coding_tools(), Approval(), include_global_instructions=False)
    session = Session(tmp_path)
    result = asyncio.run(engine.submit(session, TaskIntent("plan", RunConfig(), mode="plan")))
    assert result.plan_status == "pending"
    (tmp_path / "new-input.txt").write_text("external change")
    denied = confirm(engine, session, result.plan)
    assert denied.stop_reason == "plan_stale" and "input_listing_changed" in denied.error


def test_text_only_plan_without_input_evidence_is_not_confirmable(tmp_path):
    engine = build_engine(
        FakeProvider(response(text="Unverified plan")), coding_tools(), Approval()
    )
    session = Session(tmp_path)
    result = asyncio.run(engine.submit(session, TaskIntent("plan", RunConfig(), mode="plan")))
    assert result.status == "completed" and result.plan_status == "invalidated"
    assert engine.get_plan(session).reason == "no_input_evidence"
    assert confirm(engine, session, result.plan).stop_reason == "plan_not_pending"


def test_input_changes_after_confirmation_are_checked_before_first_mutation(tmp_path):
    def after_confirmation(request):
        (tmp_path / "input.txt").write_text("external change during model request")
        return write_result()

    engine, session, planned, _, approval = setup_plan(tmp_path, after_confirmation)
    result = confirm(engine, session, planned.plan)
    assert result.stop_reason == "plan_stale" and result.status == "failed"
    assert len(approval.requests) == 1  # Plan confirmation did not bypass tool approval.
    assert not (tmp_path / "result.txt").exists()
    assert engine.get_plan(session).status == "invalidated"


def test_tool_denial_after_plan_confirmation_does_not_write_and_plan_cannot_be_reused(tmp_path):
    engine, session, planned, _, _ = setup_plan(
        tmp_path, write_result(), response(text="denied"), approval=Approval(False)
    )
    result = confirm(engine, session, planned.plan)
    assert result.status == "completed" and not (tmp_path / "result.txt").exists()
    assert confirm(engine, session, planned.plan).stop_reason == "plan_already_used"


def test_owner_and_workspace_are_checked(tmp_path):
    engine, session, planned, provider, _ = setup_plan(tmp_path)
    session.user_id = "another-user"
    assert confirm(engine, session, planned.plan).stop_reason == "plan_not_found"
    assert len(provider.requests) == 2
    session.user_id = "local"
    other = tmp_path / "other"
    other.mkdir()
    (other / "input.txt").write_text("original")
    session.workspace = other
    engine.session_directory = tmp_path / ".omniassistant/sessions"
    assert confirm(engine, session, planned.plan).stop_reason == "plan_stale"


def test_stale_session_view_cannot_confirm_twice(tmp_path):
    engine, session, planned, _, _ = setup_plan(tmp_path, write_result(), response(text="done"))
    store = JournalRepository(tmp_path / ".omniassistant/sessions")
    stale = store.load(tmp_path, session.session_id)
    assert confirm(engine, session, planned.plan).status == "completed"
    another = build_engine(
        FakeProvider(), coding_tools(), Approval(), include_global_instructions=False
    )
    result = confirm(another, stale, planned.plan)
    assert result.stop_reason == "log_error"


def test_interrupted_claim_is_not_reusable_after_process_recovery(tmp_path, monkeypatch):
    from omniassistant.sessions.service import SessionWrite

    engine, session, planned, _, _ = setup_plan(tmp_path)
    start = SessionWrite.start

    def crash(*args, **kwargs):
        raise RuntimeError("crash after claim")

    monkeypatch.setattr(SessionWrite, "start", crash)
    result = confirm(engine, session, planned.plan)
    assert result.status == "failed"
    monkeypatch.setattr(SessionWrite, "start", start)
    resumed = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert confirm(engine, resumed, planned.plan).stop_reason == "plan_already_used"


@pytest.mark.parametrize(
    "text", ["/approve-plan", "/approve-plan id", "/approve-plan id 0", "/approve-plan id 1 extra"]
)
def test_confirmation_command_requires_exact_reference(text):
    with pytest.raises(ValueError):
        dispatch(text, RunConfig())


def test_confirmation_command_creates_typed_control_intent():
    intent = dispatch("/approve-plan abc 2", RunConfig())
    assert isinstance(intent, ConfirmPlanIntent) and intent.plan.version == 2


def test_revisions_replay_with_original_versions_retained(tmp_path):
    engine, session, planned, _, _ = setup_plan(tmp_path)
    revision = engine.revise_plan(session, planned.plan, "Different explicit plan")
    engine.reject_plan(session, revision.ref)
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert engine.get_plan(restored, planned.plan).status == "invalidated"
    assert engine.get_plan(restored).status == "rejected"
    rows = [
        json.loads(line)
        for line in (tmp_path / ".omniassistant/sessions" / (session.session_id + ".jsonl"))
        .read_text()
        .splitlines()
    ]
    assert len([row for row in rows if row["type"] == "plan"]) == 4


@pytest.mark.parametrize("environment", ["sandbox", "evaluation"])
def test_confirmed_plan_executes_in_the_same_bound_environment(tmp_path, environment):
    import httpx
    from test_agent_env import MANAGER, AgentEnvFixture

    from omniassistant.services.workspace.agent_env import AgentEnvWorkspace
    from omniassistant.services.workspace.evaluation import EvaluationWorkspace

    (tmp_path / "input.txt").write_text("original")
    api = AgentEnvFixture()
    approval = Approval()

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.reply)) as client:

            def factory(session, events):
                if environment == "evaluation":
                    return EvaluationWorkspace(tmp_path, "fixture-image")
                return AgentEnvWorkspace(
                    MANAGER,
                    tmp_path,
                    events,
                    ("input.txt",),
                    ("result.txt",),
                    client=client,
                    manager_token="manager-secret",
                )

            engine = build_engine(
                FakeProvider(
                    response(call("read_file", {"path": "input.txt"})),
                    response(text="Create result.txt"),
                    write_result(),
                    response(text="done"),
                ),
                coding_tools(),
                approval,
                include_global_instructions=False,
                execution_factory=factory,
            )
            session = Session(tmp_path)
            plan = await engine.submit(session, TaskIntent("plan", RunConfig(), mode="plan"))
            assert plan.plan_status == "pending", plan.error
            result = await engine.confirm_plan(session, ConfirmPlanIntent(plan.plan, RunConfig()))
            assert result.status == "completed", result.error
            assert len(approval.requests) == 1

    asyncio.run(scenario())
    if environment == "sandbox":
        assert api.files["result.txt"] == b"verified"
    else:
        assert (tmp_path / "result.txt").read_text() == "verified"


def test_concurrent_confirmation_cannot_create_a_second_execution(tmp_path):
    engine, session, planned, _, _ = setup_plan(tmp_path, write_result(), response(text="done"))
    stale = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )

    async def scenario():
        waiting, release = asyncio.Event(), asyncio.Event()

        class Waiting:
            async def approve(self, request):
                waiting.set()
                await release.wait()
                return True

        engine.approval = Waiting()
        first = asyncio.create_task(
            engine.confirm_plan(session, ConfirmPlanIntent(planned.plan, RunConfig()))
        )
        await waiting.wait()
        second_provider = FakeProvider()
        second_engine = build_engine(
            second_provider, coding_tools(), Approval(), include_global_instructions=False
        )
        second = await second_engine.confirm_plan(
            stale, ConfirmPlanIntent(planned.plan, RunConfig())
        )
        assert second.stop_reason == "log_error" and not second_provider.requests
        release.set()
        assert (await first).status == "completed"

    asyncio.run(scenario())
    assert (tmp_path / "result.txt").read_text() == "verified"


def test_cli_can_resume_review_and_confirm_a_specific_plan(tmp_path, monkeypatch, capsys):
    from omniassistant.entrypoints import cli

    (tmp_path / "input.txt").write_text("original")

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(
        response(call("read_file", {"path": "input.txt"})),
        response(text="Create result.txt"),
        write_result(),
        response(text="done"),
    )
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: provider)
    monkeypatch.setattr(cli, "TerminalApproval", lambda: Approval(True))
    base = [
        "--execution",
        "local",
        "--workspace",
        str(tmp_path),
        "--env-file",
        str(tmp_path / "missing"),
        "--json",
    ]
    assert (
        asyncio.run(cli.run_cli(cli.parser().parse_args([*base, "--mode", "plan", "Plan change"])))
        == 0
    )
    first = json.loads(capsys.readouterr().out)
    assert first["plan_status"] == "pending"
    ref = first["plan"]
    command = f"/approve-plan {ref['plan_id']} {ref['version']}"
    assert (
        asyncio.run(cli.run_cli(cli.parser().parse_args([*base, "--resume", "last", command]))) == 0
    )
    completed = json.loads(capsys.readouterr().out)
    assert completed["plan"] == ref and completed["plan_status"] == "approved"
    assert completed["run_id"] != first["run_id"]
    assert (tmp_path / "result.txt").read_text() == "verified"


def test_confirmation_cannot_overwrite_its_source_run_log(tmp_path):
    engine, session, planned, provider, _ = setup_plan(tmp_path)
    trace = Path(planned.log_path).read_bytes()
    with pytest.raises(PlanError, match="new Run ID"):
        asyncio.run(
            engine.confirm_plan(
                session, ConfirmPlanIntent(planned.plan, RunConfig(), run_id=planned.run_id)
            )
        )
    assert Path(planned.log_path).read_bytes() == trace and len(provider.requests) == 2


def test_unjournaled_context_mutation_also_invalidates_confirmation(tmp_path):
    from omniassistant.contracts.messages import Message

    engine, session, planned, provider, _ = setup_plan(tmp_path)
    session.history.append(Message("user", "Different requirements"))
    result = confirm(engine, session, planned.plan)
    assert result.stop_reason == "plan_stale" and "context_changed" in result.error
    assert len(provider.requests) == 2


def test_truncated_read_evidence_never_produces_a_confirmable_plan(tmp_path, monkeypatch):
    from omniassistant.services.workspace.local import LocalWorkspace

    async def incomplete(self, path):
        return [], True

    monkeypatch.setattr(LocalWorkspace, "files", incomplete)
    engine = build_engine(
        FakeProvider(
            response(call("search_code", {"pattern": "x"})), response(text="Incomplete plan")
        ),
        coding_tools(),
        Approval(),
    )
    session = Session(tmp_path)
    planned = asyncio.run(engine.submit(session, TaskIntent("plan", RunConfig(), mode="plan")))
    assert planned.plan_status == "invalidated"
    assert engine.get_plan(session).reason == "input_listing_incomplete"
    assert confirm(engine, session, planned.plan).stop_reason == "plan_not_pending"


@pytest.mark.parametrize("corruption", ["empty_evidence", "bad_digest", "invalid_state"])
def test_corrupt_plan_records_are_rejected_during_restore(tmp_path, corruption):
    engine, session, _, _, _ = setup_plan(tmp_path)
    store = JournalRepository(tmp_path / ".omniassistant/sessions")
    path = store.path(session.session_id)
    records = [json.loads(line) for line in path.read_text().splitlines()]
    saved = next(row["plan"] for row in records if row["type"] == "plan")
    if corruption == "empty_evidence":
        saved["inputs"]["reads"] = []
    elif corruption == "bad_digest":
        saved["context_digest"] = "unknown"
    else:
        saved["status"] = "approved"  # No execution Run ID is bound.
    path.write_text("".join(json.dumps(row) + "\n" for row in records))
    with pytest.raises(ValueError, match="Invalid session journal"):
        store.load(tmp_path, session.session_id)
