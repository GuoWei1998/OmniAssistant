"""Read-only child execution through the real loop; no external model or service required."""

import asyncio
import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from helpers import Approval, FakeProvider, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.config import Settings
from omniassistant.contracts.hooks import HookHandlerSpec, HookResult, HookSpec
from omniassistant.contracts.messages import Message, ModelRequest, Usage
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.contracts.tasks import TaskLimits
from omniassistant.errors import EventLogError, ModelError, ToolError
from omniassistant.hooks import HookRegistry
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.infrastructure.trace.jsonl import JsonlEventSink
from omniassistant.infrastructure.transport.worker_protocol import public_event
from omniassistant.permissions.service import PermissionService
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.sessions.transcript import Session
from omniassistant.tasks.budget import RunBudget
from omniassistant.tasks.capabilities import BorrowedReadOnlyWorkspace
from omniassistant.tools import coding_tools

USAGE = Usage(10, 2, 1)


def model(*calls, text="", usage=USAGE):
    return replace(response(*calls, text=text), usage=usage)


def delegate(call_id="delegate"):
    return call(
        "delegate_analysis",
        {
            "task": "Read input.txt and explain the permission checks.",
            "relevant_paths": ["input.txt"],
        },
        call_id,
    )


def report():
    return json.dumps(
        {
            "summary": "Analysis complete",
            "findings": [{"path": "input.txt", "detail": "Read-only review finding"}],
            "limitations": [],
        }
    )


def build(provider, **options):
    return build_engine(
        provider,
        coding_tools(),
        Approval(),
        include_global_instructions=False,
        task_limits=options.pop("task_limits", TaskLimits()),
        **options,
    )


def run(agent, session, **options):
    return asyncio.run(
        agent.submit(session, TaskIntent("Analyze the input", RunConfig(), **options))
    )


def trace(result):
    return [json.loads(line) for line in Path(result.log_path).read_text().splitlines()]


def child_ref(result):
    return next(e["data"] for e in trace(result) if e["type"] == "task.created")


def test_parent_child_sessions_isolate_history_and_usage_is_counted_once(tmp_path):
    (tmp_path / "input.txt").write_text("CHILD_READ_BODY")
    provider = FakeProvider(
        model(delegate()),
        model(call("read_file", {"path": "input.txt"})),
        model(text=report()),
        model(text="parent answer"),
    )
    session = Session(tmp_path, user_id="owner", history=[Message("user", "PARENT_HISTORY_ONLY")])
    agent = build(provider)
    result = run(agent, session)
    assert result.status == "completed", result.error
    assert result.usage == Usage(40, 8, 4)
    assert result.usage_report == {
        "requests": 4,
        "own": asdict(Usage(20, 4, 2)),
        "complete": True,
        "reserved_or_reported_tokens": 48,
    }
    assert session.last_usage == USAGE
    assert "PARENT_HISTORY_ONLY" not in str(provider.requests[1].messages)
    assert "CHILD_READ_BODY" in str(provider.requests[2].messages)
    assert "CHILD_READ_BODY" not in str(session.history)
    assert {t.name for t in provider.requests[1].tools} == {"read_file", "search_code"}
    assert provider.requests[1].max_output_tokens == 2048
    ref = child_ref(result)
    assert ref["parent_run_id"] == result.run_id and ref["parent_session_id"] == session.session_id
    assert ref["child_session_id"] != session.session_id
    directory = Path(result.log_path).parent
    child = JournalRepository(directory / "child-sessions").load(tmp_path, ref["child_session_id"])
    assert child.history[-1].content == report() and not child.interrupted
    child_trace = directory / "children" / ref["child_run_id"] / "events.jsonl"
    started = json.loads(child_trace.read_text().splitlines()[0])
    assert started["data"]["user_id"] == "owner"
    assert started["data"]["parent_task"]["task_id"] == ref["task_id"]
    assert [e["type"] for e in trace(result)].count("task.finished") == 1


def test_parent_keeps_workspace_after_child_and_closes_it_once(tmp_path):
    class OwnedWorkspace(LocalWorkspace):
        closes = 0

        async def close(self):
            self.closes += 1
            await super().close()

    workspace = OwnedWorkspace(tmp_path)

    def parent_continues(request):
        assert workspace.closes == 0
        return model(call("write_file", {"path": "result.txt", "content": "verified"}))

    provider = FakeProvider(
        model(delegate()), model(text=report()), parent_continues, model(text="done")
    )
    result = run(build(provider, execution_factory=lambda s, e: workspace), Session(tmp_path))
    assert result.status == "completed" and workspace.closes == 1
    assert (tmp_path / "result.txt").read_text() == "verified"


@pytest.mark.parametrize(
    "forged",
    [
        call("write_file", {"path": "bad", "content": "x"}),
        call("execute_command", {"argv": ["touch", "bad"]}),
        delegate("nested"),
        call("EnterPlanMode", {}),
        call("mcp__weather__query", {}),
    ],
)
def test_child_cannot_expand_tool_set_or_spawn_children(tmp_path, forged):
    provider = FakeProvider(
        model(delegate()), model(forged), model(text=report()), model(text="done")
    )
    result = run(build(provider), Session(tmp_path))
    assert result.status == "completed" and not (tmp_path / "bad").exists()
    denied = json.loads(provider.requests[2].messages[-1].content)
    assert denied["error_code"] == "unknown_tool"
    assert len([e for e in trace(result) if e["type"] == "task.created"]) == 1


@pytest.mark.parametrize(
    "method,args",
    [
        ("write", ("bad", b"x")),
        ("command", (["touch", "bad"], ".", 1, 1024)),
        ("prepare_command", (".",)),
        ("read_for_write", ("bad", 1024)),
    ],
)
def test_borrowed_view_rejects_mutation_and_does_not_close_owner(tmp_path, method, args):
    async def scenario():
        base = LocalWorkspace(tmp_path)
        view = BorrowedReadOnlyWorkspace(base)
        with pytest.raises(ToolError) as caught:
            kwargs = {"expected_hash": None, "limit": 1024} if method == "write" else {}
            await getattr(view, method)(*args, **kwargs)
        assert caught.value.code == "subagent_read_only"
        assert await view.export(tmp_path / "exports") is None
        await view.close()
        assert not (tmp_path / "exports").exists()
        await base.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("decision", ["deny", "ask"])
def test_child_inherits_parent_task_rules_without_prompting_for_approval(tmp_path, decision):
    (tmp_path / "input.txt").write_text("private")
    provider = FakeProvider(
        model(delegate()),
        model(call("read_file", {"path": "input.txt"})),
        model(text=report()),
        model(text="done"),
    )
    result = run(
        build(provider),
        Session(tmp_path),
        permission_rules=(PermissionRule("read_file", decision),),
    )
    assert result.status == "completed"
    tool = json.loads(provider.requests[2].messages[-1].content)
    assert tool["status"] == "denied" and tool["error_code"] == "policy_denied"
    assert not any(e["type"] == "approval.requested" for e in trace(result))


def test_live_parent_revocation_and_fixed_project_rules(tmp_path):
    (tmp_path / "input.txt").write_text("secret")
    (tmp_path / "AGENTS.md").write_text("ORIGINAL_RULE")
    permissions = PermissionService()

    def parent_request(request):
        (tmp_path / "AGENTS.md").write_text("LATER_RULE")
        return model(delegate())

    def child_request(request):
        assert "ORIGINAL_RULE" in request.messages[0].content
        assert "LATER_RULE" not in request.messages[0].content
        permissions.replace_rules(host_rules=(PermissionRule("read_file", "deny"),))
        return model(call("read_file", {"path": "input.txt"}))

    provider = FakeProvider(parent_request, child_request, model(text=report()), model(text="done"))
    result = run(build(provider, permissions=permissions), Session(tmp_path))
    assert result.status == "completed"
    assert json.loads(provider.requests[2].messages[-1].content)["status"] == "denied"


def test_second_delegation_is_refused_and_plan_never_starts_a_child(tmp_path):
    provider = FakeProvider(
        model(delegate()), model(text=report()), model(delegate("second")), model(text="done")
    )
    result = run(build(provider), Session(tmp_path))
    assert result.status == "completed" and len(provider.requests) == 4
    assert json.loads(provider.requests[-1].messages[-1].content)["error_code"] == "subagent_limit"
    other = FakeProvider(model(delegate()), model(text="discussion"))
    result = run(build(other), Session(tmp_path), mode="plan")
    assert not any(e["type"] == "task.created" for e in trace(result))
    assert "delegate_analysis" not in {t.name for t in other.requests[0].tools}
    assert json.loads(other.requests[-1].messages[-1].content)["error_code"] == "plan_read_only"


@pytest.mark.parametrize(
    "text",
    [
        "not JSON",
        "{}",
        '{"summary":"x","findings":[],"limitations":false}',
        json.dumps(
            {"summary": "x", "findings": [{"path": "../escape", "detail": "x"}], "limitations": []}
        ),
        "x" * 10000,
    ],
)
def test_invalid_child_report_is_an_explicit_tool_error(tmp_path, text):
    provider = FakeProvider(model(delegate()), model(text=text), model(text="explained failure"))
    result = run(build(provider), Session(tmp_path))
    assert result.status == "completed"
    tool = json.loads(provider.requests[-1].messages[-1].content)
    assert tool["status"] == "error" and tool["content"]["stop_reason"] == "subagent_report_invalid"
    assert tool["content"]["report"] is None


def test_fenced_child_report_is_accepted(tmp_path):
    fenced = "```json\n" + report() + "\n```"
    provider = FakeProvider(model(delegate()), model(text=fenced), model(text="parent answer"))
    result = run(build(provider), Session(tmp_path))
    assert result.status == "completed"
    tool = json.loads(provider.requests[-1].messages[-1].content)
    assert tool["status"] == "ok" and tool["content"]["report"] == json.loads(report())


def test_child_step_limit_is_reported_without_more_model_work(tmp_path):
    provider = FakeProvider(
        model(delegate()),
        model(call("read_file", {"path": "missing"})),
        model(text="parent explains limit"),
    )
    result = run(build(provider, task_limits=TaskLimits(child_steps=1)), Session(tmp_path))
    assert result.status == "completed"
    tool = json.loads(provider.requests[-1].messages[-1].content)
    assert tool["content"]["status"] == "limited" and tool["content"]["stop_reason"] == "max_steps"
    assert len(provider.requests) == 3


def test_cancel_and_timeout_join_child_before_parent_cleanup(tmp_path):
    async def scenario(cancel):
        entered, exited = asyncio.Event(), asyncio.Event()

        class Provider(FakeProvider):
            async def complete(self, request):
                if len(self.requests) == 1:
                    self.requests.append(request)
                    entered.set()
                    try:
                        await asyncio.sleep(10)
                    finally:
                        exited.set()
                return await super().complete(request)

        class Workspace(LocalWorkspace):
            async def close(self):
                assert exited.is_set()
                await super().close()

        provider = Provider(model(delegate()), model(text="parent explains timeout"))
        agent = build(
            provider,
            task_limits=TaskLimits(child_timeout_s=1 if cancel else 0.02),
            execution_factory=lambda s, e: Workspace(tmp_path),
        )
        session = Session(tmp_path)
        running = asyncio.create_task(
            agent.submit(
                session,
                TaskIntent("analyze", RunConfig(), run_id="cancel" if cancel else "timeout"),
            )
        )
        await entered.wait()
        if cancel:
            assert agent.cancel("cancel")
        result = await running
        assert exited.is_set() and session.usable
        assert result.status == ("cancelled" if cancel else "completed")
        assert result.usage.input is None and not result.usage_report["complete"]
        assert not [
            t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()
        ]
        ref = child_ref(result)
        child = JournalRepository(Path(result.log_path).parent / "child-sessions").load(
            tmp_path, ref["child_session_id"]
        )
        assert not child.interrupted
        if not cancel:
            tool = json.loads(provider.requests[-1].messages[-1].content)
            assert tool["content"]["stop_reason"] == "subagent_timeout"

    asyncio.run(scenario(True))
    asyncio.run(scenario(False))


def test_hooks_apply_inside_child_and_parent_scope_is_visible(tmp_path):
    seen = []

    async def handler(context, options):
        seen.append((context.run_id, context.event))
        if context.event == "before_tool" and context.data["tool"] == "read_file":
            return HookResult("block", "protected")
        return HookResult()

    hooks = HookRegistry(
        (HookSpec("guard", "before_tool", "guard"),), (HookHandlerSpec("guard", "v1", handler),)
    )
    provider = FakeProvider(
        model(delegate()),
        model(call("read_file", {"path": "input.txt"})),
        model(text=report()),
        model(text="done"),
    )
    result = run(build(provider, hooks=hooks), Session(tmp_path))
    assert result.status == "completed"
    assert json.loads(provider.requests[2].messages[-1].content)["error_code"] == "hook_blocked"
    assert len({run_id for run_id, _ in seen}) == 2


def test_child_log_failure_stops_parent_instead_of_becoming_an_ordinary_report(tmp_path):
    class Sink(JsonlEventSink):
        def append(self, event):
            if event["type"] == "run.started" and event["data"].get("parent_task"):
                raise EventLogError("fixture")
            super().append(event)

    provider = FakeProvider(model(delegate()))
    session = Session(tmp_path)
    result = run(build(provider, sink_factory=Sink), session)
    assert result.stop_reason == "log_error" and not session.usable
    assert len(provider.requests) == 1


def test_root_request_and_token_limits_include_child_work(tmp_path):
    provider = FakeProvider(model(delegate()), model(text=report()))
    result = run(build(provider, task_limits=TaskLimits(max_requests=2)), Session(tmp_path))
    assert result.status == "limited" and result.stop_reason == "task_budget"
    assert len(provider.requests) == 2 and result.usage == Usage(20, 4, 2)
    provider = FakeProvider()
    result = run(build(provider, task_limits=TaskLimits(max_tokens=1)), Session(tmp_path))
    assert result.stop_reason == "task_budget" and not provider.requests
    assert result.usage == Usage(0, 0, 0)


def test_ledger_deduplicates_charges_and_retains_unknown_reservation():
    budget = RunBudget(TaskLimits())
    request = ModelRequest("fixture", (Message("user", "test"),), (), 100)
    key = budget.reserve("root", request)
    budget.settle(key, USAGE)
    budget.settle(key, Usage(999, 999, 999))
    assert budget.usage() == USAGE and budget.committed == 12
    unknown = budget.reserve("child", request)
    budget.settle(unknown)
    assert budget.committed > 100 and budget.usage().input is None
    assert not budget.report("root")["complete"]


def test_restoring_parent_does_not_replay_child_or_mix_child_history(tmp_path):
    provider = FakeProvider(model(delegate()), model(text=report()), model(text="done"))
    session = Session(tmp_path)
    first = run(build(provider), session)
    store = JournalRepository(tmp_path / ".omniassistant/sessions")
    restored = store.load(tmp_path, session.session_id)
    next_provider = FakeProvider(model(text="next answer"))
    second = run(build(next_provider), restored)
    assert first.run_id != second.run_id and len(next_provider.requests) == 1
    assert not any(e["type"] == "task.created" for e in trace(second))


def test_public_task_events_exclude_prompt_report_and_child_model_messages():
    event = {
        "type": "task.created",
        "data": {"task_id": "id", "child_run_id": "child", "task": "PRIVATE", "report": "PRIVATE"},
    }
    assert "PRIVATE" not in json.dumps(public_event(event))


@pytest.mark.parametrize(
    "limits",
    [
        {"child_steps": True},
        {"max_requests": 1001},
        {"child_timeout_s": float("inf")},
        {"max_tokens": 0},
        {"unknown": 1},
    ],
)
def test_host_limits_reject_invalid_input(tmp_path, monkeypatch, limits):
    monkeypatch.setenv("OMNIASSISTANT_TASK_LIMITS", json.dumps(limits))
    with pytest.raises(ValueError, match="TASK_LIMITS"):
        Settings.load(str(tmp_path / "missing"))


def test_library_default_remains_without_delegation():
    provider = FakeProvider()
    agent = build_engine(provider, coding_tools(), Approval())
    assert agent.registry.get("delegate_analysis") is None


def test_cli_default_delegation_and_explicit_disable(tmp_path, monkeypatch, capsys):
    from test_skill_cli import arguments

    from omniassistant.entrypoints import cli

    class Provider(FakeProvider):
        closed = False

        async def aclose(self):
            self.closed = True

    provider = Provider(model(delegate()), model(text=report()), model(text="done"))
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: provider)
    assert asyncio.run(cli.run_cli(arguments(tmp_path, "Delegate an analysis"))) == 0
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["usage"] == asdict(Usage(30, 6, 3))
    assert result["usage_report"]["requests"] == 3 and "[subagent]" in output.err
    assert provider.closed
    monkeypatch.setenv("OMNIASSISTANT_SUBAGENTS_ENABLED", "false")
    provider = Provider(model(text="direct answer"))
    assert asyncio.run(cli.run_cli(arguments(tmp_path, "Direct analysis"))) == 0
    assert "delegate_analysis" not in {t.name for t in provider.requests[0].tools}


def test_web_worker_keeps_one_backend_run_and_does_not_publish_child_model_messages(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from uuid import uuid4

    import httpx

    from omniassistant.entrypoints import web_worker

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(model(delegate()), model(text=report()), model(text="parent answer"))
    monkeypatch.setattr(web_worker, "DeepSeekProvider", lambda *a, **kw: provider)
    published, requests = [], []

    async def publish(queue, body):
        published.append((queue, body))

    def backend(request):
        requests.append(request.url.path)
        return httpx.Response(200, json={"allowed": True, "cancelled": False})

    async def scenario():
        async with httpx.AsyncClient(
            base_url="http://backend.example", transport=httpx.MockTransport(backend)
        ) as api:
            worker = SimpleNamespace(
                api=api,
                private=tmp_path / "private",
                snapshots=tmp_path / "snapshots",
                artifacts=tmp_path / "artifacts",
                approval_timeout=30,
                publish=publish,
                settings=Settings(api_key="fixture", agent_env_url="http://unused.example"),
            )
            run_id = str(uuid4())
            job = web_worker.Job(worker, run_id, str(uuid4()))
            result = await job.execute(
                {
                    "kind": "task",
                    "task": "analyze",
                    "session_id": str(uuid4()),
                    "snapshot_id": None,
                    "manifest": [],
                    "exports": [],
                    "config": {
                        "model_id": "deepseek-flash",
                        "default_limit": 200000,
                        "context_window": 1000000,
                    },
                }
            )
            await job.project()
            assert result["status"] == "completed" and result["usage"] == asdict(Usage(30, 6, 3))
            assert result["usage_report"]["requests"] == 3
            assert job.sandbox.sandbox_id is None and job.sandbox.closed
            assert all(body["run_id"] == run_id for _, body in published)
            assert all(path == f"/internal/runs/{run_id}/control" for path in requests)
            assert any(
                body["type"] == "task.finished" for queue, body in published if queue == "event"
            )
            assert report() not in json.dumps(published)

    asyncio.run(scenario())


def test_gateway_retry_reserves_each_attempt_and_marks_missing_usage_incomplete(tmp_path):
    provider = FakeProvider(ModelError("http", "temporary", retryable=True), model(text="done"))
    agent = build(provider)
    result = asyncio.run(
        agent.submit(Session(tmp_path), TaskIntent("test retry", RunConfig(max_retries=1)))
    )
    assert result.status == "completed" and result.usage.input is None
    assert result.usage_report["requests"] == 2 and not result.usage_report["complete"]
    ids = [e["data"]["usage_id"] for e in trace(result) if e["type"] == "model.requested"]
    assert len(set(ids)) == 2


def test_reported_usage_survives_protocol_validation_failure(tmp_path):
    invalid = replace(model(text="answer"), finish_reason="tool_calls")
    result = run(build(FakeProvider(invalid)), Session(tmp_path))
    assert result.stop_reason == "protocol" and result.usage == USAGE
    assert result.usage_report["complete"]


def test_summary_calls_are_included_in_root_budget(tmp_path):
    from test_context import summary

    provider = FakeProvider(
        replace(summary(), usage=USAGE), model(delegate()), model(text=report()), model(text="done")
    )
    session = Session(
        tmp_path, history=[Message("assistant", "x" * 21000), Message("assistant", "y" * 3000)]
    )
    result = asyncio.run(
        build(provider).submit(
            session,
            TaskIntent(
                "Analyze",
                RunConfig(
                    context_limit=15000,
                    max_output_tokens=500,
                    compact_threshold=0.6,
                    retain_ratio=0.05,
                ),
            ),
        )
    )
    assert result.status == "completed", result.error
    assert result.usage == Usage(40, 8, 4) and result.usage_report["requests"] == 4
    assert any(e["type"] == "context.compacted" for e in trace(result))


def test_repeated_parent_cancel_does_not_interrupt_child_cleanup(tmp_path):
    async def scenario():
        entered, cleaning, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Provider(FakeProvider):
            async def complete(self, request):
                if self.requests:
                    self.requests.append(request)
                    entered.set()
                    try:
                        await asyncio.sleep(10)
                    finally:
                        cleaning.set()
                        await asyncio.sleep(0.02)
                        cleaned.set()
                return await super().complete(request)

        provider = Provider(model(delegate()))
        agent = build(provider)
        running = asyncio.create_task(
            agent.submit(
                Session(tmp_path), TaskIntent("Analyze", RunConfig(), run_id="repeat-cancel")
            )
        )
        await entered.wait()
        agent.cancel("repeat-cancel")
        await cleaning.wait()
        agent.cancel("repeat-cancel")
        result = await running
        assert result.status == "cancelled" and cleaned.is_set()
        assert not [
            t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()
        ]

    asyncio.run(scenario())


def test_delegate_permission_denial_starts_no_child(tmp_path):
    provider = FakeProvider(model(delegate()), model(text="denied"))
    policy = PermissionService(host_rules=(PermissionRule("delegate_analysis", "deny"),))
    result = run(build(provider, permissions=policy), Session(tmp_path))
    assert result.status == "completed"
    assert not any(e["type"] == "task.created" for e in trace(result))
    assert len(provider.requests) == 2


def test_final_log_failure_keeps_reported_child_usage(tmp_path):
    class Sink(JsonlEventSink):
        def append(self, event):
            if event["type"] == "run.finished" and event["data"]["usage_report"]["requests"] == 3:
                raise EventLogError("fixture")
            super().append(event)

    provider = FakeProvider(model(delegate()), model(text=report()), model(text="done"))
    result = run(build(provider, sink_factory=Sink), Session(tmp_path))
    assert result.stop_reason == "log_error"
    assert result.usage == Usage(30, 6, 3) and result.usage_report["complete"]


def test_invalid_usage_counters_do_not_refund_reservations():
    budget = RunBudget(TaskLimits())
    request = ModelRequest("fixture", (Message("user", "test"),), (), 100)
    key = budget.reserve("root", request)
    before = budget.committed
    budget.settle(key, Usage(-1000, True, None))
    assert budget.committed == before and budget.usage().input is None
    assert not budget.report("root")["complete"]


def test_child_and_parent_reuse_one_agent_env_lease_and_export_parent_changes(tmp_path):
    import httpx
    from test_agent_env import MANAGER, SANDBOX, AgentEnvFixture

    from omniassistant.services.workspace.agent_env import AgentEnvWorkspace

    (tmp_path / "input.txt").write_text("original")
    fixture = AgentEnvFixture()
    provider = FakeProvider(
        model(delegate()),
        model(call("read_file", {"path": "input.txt"})),
        model(text=report()),
        model(call("write_file", {"path": "result.txt", "content": "verified"})),
        model(text="done"),
    )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(fixture.reply)) as client:

            def workspace(session, events):
                return AgentEnvWorkspace(
                    MANAGER,
                    session.workspace,
                    events,
                    ("input.txt",),
                    ("result.txt",),
                    client=client,
                    manager_token="manager-secret",
                )

            result = await build(provider, execution_factory=workspace).submit(
                Session(tmp_path), TaskIntent("analyze then write", RunConfig())
            )
            assert result.status == "completed", result.error
            assert Path(result.export_path, "result.txt").read_text() == "verified"
            assert not client.is_closed  # The host still owns this supplied client.
            assert (
                "original"
                in json.loads(provider.requests[2].messages[-1].content)["content"]["text"]
            )
            assert len([r for r in fixture.requests if r[2] == "/v1/sandboxes"]) == 1
            assert [r for r in fixture.requests if r[0] == "DELETE"] == [
                ("DELETE", "manager.example", f"/v1/sandboxes/{SANDBOX}")
            ]
            assert (tmp_path / "input.txt").read_text() == "original"

    asyncio.run(scenario())


def test_malformed_adapter_result_cannot_retain_a_success_status(tmp_path):
    from omniassistant.contracts.runs import RunResult

    class MalformedRunner:
        async def run(self, request, resources):
            return RunResult(
                request.ref.child_run_id, "completed", "stop", 0, Usage(), "", final_text=42
            )

    provider = FakeProvider(model(delegate()), model(text="explained failure"))
    result = run(build(provider, agent_runner=MalformedRunner()), Session(tmp_path))
    tool = json.loads(provider.requests[-1].messages[-1].content)
    assert result.status == "completed" and tool["status"] == "error"
    assert tool["content"]["stop_reason"] == "subagent_error"
