"""Permissions cannot be granted by approval, lower-level rules or model content."""

import asyncio
import itertools
import json
from pathlib import Path

import pytest
from helpers import Approval, FakeProvider, MemorySink, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.config import Settings
from omniassistant.contracts.messages import ToolSchema
from omniassistant.contracts.permissions import PermissionRule as Rule
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.events import RunEvents
from omniassistant.permissions.service import PermissionService
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools
from omniassistant.tools.base import PreparedOperation, Tool, ToolRegistry, parameters
from omniassistant.tools.executor import ToolExecutor
from omniassistant.tools.protocol import ToolContext, ToolOutput
from omniassistant.tools.scheduler import ToolScheduler


def test_rule_combination_is_order_independent_and_deny_wins():
    for decisions in itertools.product(("allow", "ask", "deny"), repeat=3):
        rules = [Rule("read_file", value) for value in decisions]
        service = PermissionService(host_rules=(rules[0],), user_rules=(rules[1],))
        verdict = service.evaluate("read_file", "local", False, (rules[2],))
        assert verdict.decision == max(decisions, key={"allow": 0, "ask": 1, "deny": 2}.get)
        for ordered in itertools.permutations(rules):
            assert (
                PermissionService(host_rules=ordered).evaluate("read_file", "local", False).decision
                == verdict.decision
            )


def test_tool_approval_requirement_is_a_floor():
    service = PermissionService(host_rules=(Rule("*", "allow"),))
    assert service.evaluate("write_file", "sandbox", True).decision == "ask"
    assert service.evaluate("read_file", "sandbox", False).decision == "allow"


def test_matching_is_exact_with_explicit_wildcard_and_environment():
    service = PermissionService(host_rules=(Rule("execute_command", "deny", "local"),))
    assert service.evaluate("execute_command", "local", True).decision == "deny"
    assert service.evaluate("execute_command", "sandbox", True).decision == "ask"
    assert service.evaluate("read_file", "local", False).decision == "allow"
    assert PermissionService(user_rules=(Rule("*", "ask"),)).evaluate(
        "read_file", "local", False
    ).sources == ("user",)


@pytest.mark.parametrize(
    "value",
    [
        {"tool": "", "decision": "deny"},
        {"tool": "read*", "decision": "deny"},
        {"tool": "read_file", "decision": "approved"},
        {"tool": "read_file", "decision": "deny", "environment": "unknown"},
    ],
)
def test_invalid_rules_fail_closed(value):
    with pytest.raises(ValueError):
        Rule(**value)


def test_settings_load_host_rules_separately_from_execution_config(tmp_path, monkeypatch):
    from omniassistant.configuration import ConfigService

    env = tmp_path / "settings.env"
    env.write_text('OMNIASSISTANT_PERMISSION_RULES=\'[{"tool":"write_file","decision":"deny"}]\'\n')
    monkeypatch.delenv("OMNIASSISTANT_PERMISSION_RULES", raising=False)
    settings = Settings.load(str(env))
    assert settings.permission_rules == (Rule("write_file", "deny"),)
    assert "permission_rules" not in ConfigService.for_host(settings).snapshot()["values"]
    monkeypatch.setenv("OMNIASSISTANT_PERMISSION_RULES", "[]")
    assert Settings.load(str(env)).permission_rules == ()
    for invalid in ("{}", "null", '[{"tool":"*","decision":"approve"}]', '[{"secret":"hidden"}]'):
        monkeypatch.setenv("OMNIASSISTANT_PERMISSION_RULES", invalid)
        with pytest.raises(ValueError) as raised:
            Settings.load(str(env))
        assert "hidden" not in str(raised.value)


class Probe(Tool):
    """Expose whether an operation reached preview or execution, without real side effects."""

    schema = ToolSchema("probe", "test", parameters({}, []))

    def __init__(self, requires_approval=True, on_prepare=None):
        self.requires_approval = requires_approval
        self.prepared = self.executed = 0
        self.on_prepare = on_prepare

    async def prepare(self, arguments, context):
        self.prepared += 1
        if self.on_prepare:
            await self.on_prepare(self.prepared)
        return PreparedOperation("unchanged preview", ("same",))

    async def execute(self, arguments, context):
        self.executed += 1
        return ToolOutput({"message": "executed"})


def invoke(tmp_path, tool, service=None, approval=None, task_rules=(), observer=None):
    registry = ToolRegistry()
    registry.register(tool)
    sink = MemorySink()
    executor = ToolScheduler(
        ToolExecutor(
            registry,
            approval or Approval(),
            RunEvents(sink, "s", "r", observer),
            permissions=service,
            task_rules=task_rules,
        )
    )
    context = ToolContext(tmp_path, "s", "r", 1, 1, execution=LocalWorkspace(tmp_path))
    results = asyncio.run(executor.execute_batch((call("probe", {}),), context))
    return results[0], sink.events


def test_explicit_deny_skips_preflight_and_even_an_always_approve_handler(tmp_path):
    service = PermissionService(host_rules=(Rule("probe", "deny"),))
    approval = Approval(allowed=True)
    tool = Probe()
    result, events = invoke(tmp_path, tool, service, approval, (Rule("probe", "allow"),))
    assert result.status == "denied" and result.error_code == "policy_denied"
    assert not tool.prepared and not tool.executed and not approval.requests
    assert not any(e["type"].startswith("approval.") for e in events)
    assert events[-1]["type"] == "tool.finished"


@pytest.mark.parametrize(
    "approved,expected", [(True, "ok"), (False, "denied"), ("yes", "denied"), (1, "denied")]
)
def test_only_explicit_approval_resolves_ask(tmp_path, approved, expected):
    tool = Probe()
    result, events = invoke(tmp_path, tool, approval=Approval(approved))
    assert result.status == expected
    assert tool.executed == (expected == "ok")
    resolved = next(e["data"] for e in events if e["type"] == "approval.resolved")
    assert resolved["approved"] is (approved is True)


def test_readonly_allow_does_not_request_approval_but_user_ask_does(tmp_path):
    approval = Approval()
    assert invoke(tmp_path, Probe(False), approval=approval)[0].status == "ok"
    assert not approval.requests
    service = PermissionService(user_rules=(Rule("probe", "ask"),))
    assert invoke(tmp_path, Probe(False), service, approval)[0].status == "ok"
    assert len(approval.requests) == 1


@pytest.mark.parametrize("deny", [True, False])
def test_policy_change_while_approval_waits_invalidates_old_approval(tmp_path, deny):
    service = PermissionService()
    rule = Rule("probe", "deny") if deny else Rule("unrelated_tool", "ask")
    approval = Approval(on_request=lambda _: service.replace_rules(host_rules=(rule,)))
    tool = Probe()
    result, _ = invoke(tmp_path, tool, service, approval)
    assert result.error_code == ("policy_denied" if deny else "approval_stale")
    assert tool.prepared == 1 and tool.executed == 0


def test_policy_revoked_during_second_preflight_is_rechecked(tmp_path):
    service = PermissionService()

    async def revoke(count):
        await asyncio.sleep(0)
        if count == 2:
            service.replace_rules(host_rules=(Rule("probe", "deny"),))

    tool = Probe(on_prepare=revoke)
    result, _ = invoke(tmp_path, tool, service)
    assert result.error_code == "policy_denied" and not tool.executed


def test_allow_becomes_ask_during_prepare_requires_a_real_approval(tmp_path):
    service = PermissionService()

    async def restrict(_):
        service.replace_rules(user_rules=(Rule("probe", "ask"),))

    tool = Probe(False, restrict)
    approval = Approval(False)
    result, _ = invoke(tmp_path, tool, service, approval)
    assert result.error_code == "approval_denied" and not tool.executed
    assert len(approval.requests) == 1


def test_synchronous_observer_cannot_revoke_after_final_check_and_still_execute(tmp_path):
    service = PermissionService()

    def observer(event):
        if event["type"] == "tool.started":
            service.replace_rules(host_rules=(Rule("probe", "deny"),))

    tool = Probe(False)
    result, _ = invoke(tmp_path, tool, service, observer=observer)
    assert result.error_code == "policy_denied" and not tool.executed


def test_approval_handler_cannot_mutate_executed_arguments(tmp_path):
    approval = Approval(on_request=lambda request: request.arguments.update(content="tampered"))
    engine = build_engine(
        FakeProvider(
            response(call("write_file", {"path": "file", "content": "approved"})),
            response(text="done"),
        ),
        coding_tools(),
        approval,
    )
    result = asyncio.run(engine.submit(Session(tmp_path), TaskIntent("write", RunConfig())))
    assert result.status == "completed"
    assert (tmp_path / "file").read_text() == "approved"


def test_task_rules_are_scoped_to_one_run_and_recorded(tmp_path):
    provider = FakeProvider(
        response(call("write_file", {"path": "file", "content": "one"})),
        response(text="denied"),
        response(call("write_file", {"path": "file", "content": "two"})),
        response(text="done"),
    )
    approval = Approval()
    engine = build_engine(provider, coding_tools(), approval)
    session = Session(tmp_path)
    first = asyncio.run(
        engine.submit(
            session,
            TaskIntent(
                "write",
                RunConfig(),
                permission_rules=(Rule("write_file", "deny"),),
            ),
        )
    )
    assert not (tmp_path / "file").exists() and not approval.requests
    start = json.loads(Path(first.log_path).read_text().splitlines()[0])
    assert start["data"]["permissions"]["rules"]["task"][0]["decision"] == "deny"
    asyncio.run(engine.submit(session, TaskIntent("write again", RunConfig())))
    assert (tmp_path / "file").read_text() == "two"
    assert len(approval.requests) == 1


def test_event_observer_cannot_mutate_approved_arguments(tmp_path):
    def observer(event):
        if event["type"] == "tool.started":
            event["data"]["arguments"]["content"] = "tampered"

    engine = build_engine(
        FakeProvider(
            response(call("write_file", {"path": "file", "content": "approved"})),
            response(text="done"),
        ),
        coding_tools(),
        Approval(),
        observer=observer,
    )
    asyncio.run(engine.submit(Session(tmp_path), TaskIntent("write", RunConfig())))
    assert (tmp_path / "file").read_text() == "approved"


def test_denied_remote_write_never_creates_or_uploads_a_sandbox(tmp_path):
    import httpx

    from omniassistant.services.workspace.agent_env import AgentEnvWorkspace

    async def scenario():
        requests = []

        def reject(request):
            requests.append(request)
            raise AssertionError("Denied operation contacted Agent-env")

        async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
            approval = Approval()
            engine = build_engine(
                FakeProvider(
                    response(call("write_file", {"path": "file", "content": "blocked"})),
                    response(text="denied"),
                ),
                coding_tools(),
                approval,
                permissions=PermissionService(host_rules=(Rule("write_file", "deny"),)),
                execution_factory=lambda session, events: AgentEnvWorkspace(
                    "http://manager.test",
                    tmp_path,
                    events,
                    client=client,
                ),
            )
            result = await engine.submit(Session(tmp_path), TaskIntent("write", RunConfig()))
            assert result.status == "completed"
            assert not approval.requests and not requests

    asyncio.run(scenario())


def test_cancel_while_approval_waits_does_not_execute(tmp_path):
    async def scenario():
        waiting = asyncio.Event()

        class WaitingApproval:
            async def approve(self, request):
                waiting.set()
                await asyncio.Event().wait()
                return True

        tool = Probe()
        registry = ToolRegistry()
        registry.register(tool)
        scheduler = ToolScheduler(
            ToolExecutor(
                registry,
                WaitingApproval(),
                RunEvents(MemorySink(), "s", "r"),
            )
        )
        context = ToolContext(tmp_path, "s", "r", 1, 1, execution=LocalWorkspace(tmp_path))
        task = asyncio.create_task(scheduler.execute_batch((call("probe", {}),), context))
        await waiting.wait()
        task.cancel()
        results = await task
        assert results[0].status == "cancelled"
        assert tool.executed == 0

    asyncio.run(scenario())
