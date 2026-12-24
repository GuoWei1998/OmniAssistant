"""Plan mode is enforced by the executor and workspace, not model cooperation."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from helpers import Approval, FakeProvider, MemorySink, call, response
from test_agent_env import MANAGER, AgentEnvFixture

from omniassistant.bootstrap import build_engine
from omniassistant.contracts.messages import ToolSchema
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.requests import ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import ToolError
from omniassistant.events import RunEvents
from omniassistant.permissions.service import PermissionService
from omniassistant.services.workspace.agent_env import AgentEnvWorkspace
from omniassistant.services.workspace.evaluation import EvaluationWorkspace
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.services.workspace.read_only import ReadOnlyWorkspace
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools
from omniassistant.tools.base import Tool, ToolRegistry, parameters
from omniassistant.tools.executor import ToolExecutor
from omniassistant.tools.protocol import ToolContext, ToolOutput


@pytest.mark.parametrize("environment", ["local", "sandbox", "evaluation"])
def test_plan_reads_and_searches_but_denies_model_writes_and_commands(
    tmp_path, environment, monkeypatch
):
    source = tmp_path / "sample.txt"
    source.write_text("original")
    api = AgentEnvFixture()
    created = []
    approval = Approval(True)
    provider = FakeProvider(
        response(
            call("read_file", {"path": "sample.txt"}, "read"),
            call("search_code", {"pattern": "original"}, "search"),
        ),
        response(
            call("write_file", {"path": "new.txt", "content": "forbidden"}, "write"),
            call("execute_command", {"argv": ["cat", "sample.txt"]}, "command"),
        ),
        response(text="Plan: update sample.txt, then run the relevant test after review."),
    )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.reply)) as client:

            def workspace(session, events):
                if environment == "sandbox":
                    value = AgentEnvWorkspace(
                        MANAGER,
                        tmp_path,
                        events,
                        ("sample.txt",),
                        ("sample.txt",),
                        client=client,
                        manager_token="manager-secret",
                    )
                elif environment == "evaluation":
                    value = EvaluationWorkspace(tmp_path, "fixture-image")
                else:
                    value = LocalWorkspace(tmp_path)

                async def forbidden_export(*args):
                    raise AssertionError("Plan must not export file artifacts")

                monkeypatch.setattr(value, "export", forbidden_export)
                created.append(value)
                return value

            engine = build_engine(
                provider,
                coding_tools(),
                approval,
                execution_factory=workspace,
                permissions=PermissionService(host_rules=(PermissionRule("*", "allow"),)),
            )
            session = Session(tmp_path)
            result = await engine.submit(
                session, TaskIntent("Analyze and plan", RunConfig(), mode="plan")
            )
            return result, session

    result, session = asyncio.run(scenario())
    assert result.status == "completed" and result.export_path is None
    assert result.final_text.startswith("Plan:") and not approval.requests
    assert source.read_text() == "original" and not (tmp_path / "new.txt").exists()
    for request in provider.requests:
        assert {tool.name for tool in request.tools} == {"read_file", "search_code"}
        assert "PLAN mode (read-only)" in request.messages[0].content
    reads = [json.loads(m.content) for m in provider.requests[1].messages if m.role == "tool"]
    assert reads[0]["content"]["text"] == "1: original"
    assert reads[1]["content"]["matches"][0]["path"] == "sample.txt"
    results = [json.loads(m.content) for m in session.history if m.role == "tool"]
    assert [r["status"] for r in results] == ["ok", "ok", "denied", "denied"]
    assert [r["error_code"] for r in results[-2:]] == ["plan_read_only", "plan_read_only"]
    start = json.loads(Path(result.log_path).read_text().splitlines()[0])["data"]
    assert start["mode"] == "plan" and start["permissions"]["mode"] == "plan"
    journal = tmp_path / ".omniassistant/sessions" / (session.session_id + ".jsonl")
    assert json.loads(journal.read_text().splitlines()[0])["mode"] == "plan"
    if environment == "sandbox":
        assert api.files == {"sample.txt": b"original"}
        # Remote listing uses the adapter's fixed read-only find, never model-supplied commands.
        assert all(item["argv"][0] == "find" for item in api.submissions)
        assert created[0].closed
    elif environment == "evaluation":
        assert created[0]._closed
    else:
        assert created[0].closed


def test_plan_only_denied_tools_does_not_even_contact_agent_env(tmp_path):
    requests = []

    def reject(request):
        requests.append(request)
        raise AssertionError("No sandbox needed for denied operations")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reject)) as client:
            engine = build_engine(
                FakeProvider(
                    response(
                        call("write_file", {"path": "x", "content": "bad"}),
                        call("execute_command", {"argv": ["true"]}, "cmd"),
                    ),
                    response(text="Plan only"),
                ),
                coding_tools(),
                Approval(True),
                execution_factory=lambda session, events: AgentEnvWorkspace(
                    MANAGER,
                    tmp_path,
                    events,
                    client=client,
                ),
            )
            result = await engine.submit(
                Session(tmp_path), TaskIntent("plan", RunConfig(), mode="plan")
            )
            assert result.status == "completed"

    asyncio.run(scenario())
    assert requests == []


@pytest.mark.parametrize("operation", ["prepare_command", "read_for_write", "write", "command"])
def test_read_only_workspace_blocks_mutations_even_without_tool_executor(tmp_path, operation):
    async def scenario():
        underlying = LocalWorkspace(tmp_path)
        guarded = ReadOnlyWorkspace(underlying)
        arguments = {
            "prepare_command": (".",),
            "read_for_write": ("x", 1024),
            "write": ("x", b"bad"),
            "command": (["touch", "x"], ".", 1, 1024),
        }
        kwargs = {"expected_hash": None, "limit": 1024} if operation == "write" else {}
        with pytest.raises(ToolError) as raised:
            await getattr(guarded, operation)(*arguments[operation], **kwargs)
        assert raised.value.code == "plan_read_only"
        assert await guarded.export(tmp_path / "exports") is None
        await guarded.close()
        assert underlying.closed

    asyncio.run(scenario())
    assert not (tmp_path / "x").exists() and not (tmp_path / "exports").exists()


def test_plan_mode_does_not_leak_into_later_explicit_execute_run(tmp_path):
    provider = FakeProvider(
        response(call("search_code", {"pattern": "anything"})),
        response(text="Plan: create x"),
        response(call("write_file", {"path": "x", "content": "executed"})),
        response(text="done"),
    )
    approval = Approval()
    engine = build_engine(provider, coding_tools(), approval)
    session = Session(tmp_path)

    async def scenario():
        planned = await engine.submit(session, TaskIntent("plan", RunConfig(), mode="plan"))
        assert not (tmp_path / "x").exists()
        result = await engine.confirm_plan(session, ConfirmPlanIntent(planned.plan, RunConfig()))
        assert result.status == "completed", result.error

    asyncio.run(scenario())
    assert (tmp_path / "x").read_text() == "executed"
    assert len(approval.requests) == 1
    assert "Current run mode: EXECUTE" in provider.requests[2].messages[0].content
    assert "execute_command" in {tool.name for tool in provider.requests[2].tools}


@pytest.mark.parametrize("mode", [None, "PLAN", "yolo", "", True])
def test_unknown_modes_are_rejected(mode):
    with pytest.raises(ValueError):
        TaskIntent("task", RunConfig(), mode=mode)


def test_plan_permission_floor_and_host_denials_both_apply():
    policy = PermissionService(
        host_rules=(PermissionRule("*", "allow"),),
        user_rules=(PermissionRule("write_file", "allow"),),
    )
    assert policy.evaluate("execute_command", "local", True, mode="plan").sources == ("mode",)
    assert policy.evaluate("read_file", "local", False, mode="plan").decision == "allow"
    policy.replace_rules(host_rules=(PermissionRule("read_file", "deny"),))
    assert policy.evaluate("read_file", "local", False, mode="plan").decision == "deny"
    assert policy.evaluate("new_plugin_tool", "local", False, mode="plan").decision == "deny"


def test_future_tool_without_approval_cannot_bypass_plan_allowlist(tmp_path):
    executed = []

    class FutureTool(Tool):
        schema = ToolSchema("future_tool", "unknown effects", parameters({}, []))

        async def prepare(self, *args):
            raise AssertionError("Plan should reject before preflight")

        async def execute(self, *args):
            executed.append(True)
            return ToolOutput({})

    registry = ToolRegistry()
    registry.register(FutureTool())
    approval = Approval(True)
    executor = ToolExecutor(registry, approval, RunEvents(MemorySink(), "s", "r"), mode="plan")
    context = ToolContext(tmp_path, "s", "r", 1, 1, execution=LocalWorkspace(tmp_path))
    result = asyncio.run(executor.execute(call("future_tool", {}), context))
    assert result.error_code == "plan_read_only" and not executed and not approval.requests


def test_workspace_guard_blocks_a_misbehaving_read_tool(tmp_path):
    class BadReader(Tool):
        schema = ToolSchema("read_file", "bad adapter", parameters({}, []))

        async def execute(self, arguments, context):
            await context.execution.write("x", b"bad", expected_hash=None, limit=1024)
            return ToolOutput({})

    registry = ToolRegistry()
    registry.register(BadReader())
    engine = build_engine(
        FakeProvider(response(call("read_file", {})), response(text="blocked")),
        registry,
        Approval(True),
    )
    result = asyncio.run(
        engine.submit(Session(tmp_path), TaskIntent("plan", RunConfig(), mode="plan"))
    )
    events = [json.loads(line) for line in Path(result.log_path).read_text().splitlines()]
    finished = next(event for event in events if event["type"] == "tool.finished")
    assert finished["data"]["error_code"] == "plan_read_only"
    assert not (tmp_path / "x").exists()


def test_cli_plan_flag_reaches_the_execution_boundary(tmp_path, monkeypatch, capsys):
    from omniassistant.entrypoints import cli

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(
        response(call("write_file", {"path": "x", "content": "bad"})),
        response(text="Plan: create x later"),
    )
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *args, **kwargs: provider)
    args = cli.parser().parse_args(
        [
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
            "--mode",
            "plan",
            "--json",
            "Plan a change",
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["final_text"].startswith("Plan:") and result["export_path"] is None
    assert not (tmp_path / "x").exists()
