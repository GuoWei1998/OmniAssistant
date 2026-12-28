"""Official SDK integration over ASGI, without a paid model or external network."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from helpers import Approval, FakeProvider, call, response
from mcp.server.fastmcp import FastMCP
from mcp.types import Tool as ProtocolTool
from mcp.types import ToolAnnotations

from omniassistant.bootstrap import build_engine
from omniassistant.config import Settings
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import ExecutionError, ToolError
from omniassistant.integrations.mcp import client as module
from omniassistant.integrations.mcp.client import Definition, MCPClient, MCPError
from omniassistant.integrations.mcp.config import ServerConfig, load_servers
from omniassistant.integrations.mcp.tools import MCPTool, register_mcp_tools
from omniassistant.permissions.service import PermissionService
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools

TOKEN = "private-fixture-token-not-for-logs"
NAME = "mcp__fixture__echo"


def config(**changes):
    return replace(
        ServerConfig("fixture", "http://localhost:8000/mcp", ("echo",), ("echo",), TOKEN), **changes
    )


@asynccontextmanager
async def service(monkeypatch):
    state = SimpleNamespace(calls=[], delay=0, failure=False, clients=[], entered=asyncio.Event())
    mcp = FastMCP("fixture", stateless_http=True, json_response=True)

    async def echo(value: str) -> dict[str, str]:
        """Echo a value for MCP integration tests."""
        state.calls.append(value)
        state.entered.set()
        await asyncio.sleep(state.delay)
        if state.failure:
            raise ValueError("private business detail")
        return {"value": value}

    mcp.add_tool(echo, annotations=ToolAnnotations(readOnlyHint=True))
    app = mcp.streamable_http_app()

    def factory(headers=None, timeout=None, auth=None):
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            headers=headers,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            event_hooks={"response": [module._bound_response]},
        )
        state.clients.append(client)
        return client

    monkeypatch.setattr(module, "_http_client", factory)
    async with app.router.lifespan_context(app):
        yield state, mcp, echo
    assert all(client.is_closed for client in state.clients)


def test_configuration_is_explicit_validated_and_keeps_secrets_out_of_repr(tmp_path, monkeypatch):
    raw = json.dumps(
        [
            {
                "name": "weather",
                "url": "http://localhost:8000/mcp",
                "tools": ["get_current_weather"],
                "token_env": "TEST_MCP_TOKEN",
            }
        ]
    )
    monkeypatch.setenv("OMNIASSISTANT_MCP_SERVERS", raw)
    monkeypatch.setenv("TEST_MCP_TOKEN", TOKEN)
    settings = Settings.load(str(tmp_path / "missing"))
    assert settings.mcp_servers[0].token == TOKEN
    assert TOKEN not in repr(settings) and TOKEN not in repr(settings.mcp_servers)
    assert settings.mcp_servers[0].read_only == ()
    assert load_servers("[]", lambda key: "") == ()


@pytest.mark.parametrize(
    "entry",
    [
        {"name": "x", "url": "file:///tmp/mcp", "tools": ["echo"]},
        {"name": "x", "url": "http://secret@localhost/mcp", "tools": ["echo"]},
        {"name": "x", "url": "http://localhost/mcp?token=secret", "tools": ["echo"]},
        {"name": "x", "url": "http://localhost/mcp", "tools": []},
        {"name": "x", "url": "http://localhost/mcp", "tools": ["echo"], "read_only": ["other"]},
        {"name": "x", "url": "http://localhost/mcp", "tools": ["echo"], "timeout_s": 0},
        {"name": "x", "url": "http://localhost/mcp", "tools": ["echo"], "token_env": "MISSING"},
        {"name": "x", "url": "http://localhost/mcp", "tools": ["echo"], "token": "secret"},
    ],
)
def test_invalid_config_is_rejected_without_echoing_values(entry):
    with pytest.raises(ValueError) as caught:
        load_servers(json.dumps([entry]), lambda key: "")
    assert "secret" not in str(caught.value)


def test_duplicate_server_names_and_oversized_model_names_are_rejected():
    entry = {"name": "x", "url": "http://localhost/mcp", "tools": ["echo"]}
    with pytest.raises(ValueError):
        load_servers(json.dumps([entry, entry]), lambda key: "")
    with pytest.raises(ValueError):
        config(name="a" * 24, tools=("b" * 64,), read_only=())


def test_official_protocol_discovery_call_and_connection_cleanup(monkeypatch):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            client = MCPClient(config())
            (definition,) = await client.discover()
            assert definition.name == "echo" and all(http.is_closed for http in state.clients)
            result = await client.call(definition, {"value": "verified"}, read_only=True)
            assert result["structured"] == {"value": "verified"}
            assert state.calls == ["verified"] and all(http.is_closed for http in state.clients)

    asyncio.run(scenario())


def test_web_worker_uses_external_tools_without_creating_a_sandbox(monkeypatch, tmp_path):
    from uuid import uuid4

    from omniassistant.entrypoints import web_worker

    class Provider(FakeProvider):
        closed = False

        async def aclose(self):
            self.closed = True

    provider = Provider(response(call(NAME, {"value": "web verified"})), response(text="done"))
    monkeypatch.setattr(web_worker, "DeepSeekProvider", lambda *args, **kwargs: provider)
    published = []

    async def publish(queue, body):
        published.append((queue, body))

    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            async with httpx.AsyncClient(
                base_url="http://backend.example",
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, json={"allowed": True, "cancelled": False})
                ),
            ) as api:
                worker = SimpleNamespace(
                    api=api,
                    private=tmp_path / "private",
                    snapshots=tmp_path / "snapshots",
                    artifacts=tmp_path / "artifacts",
                    approval_timeout=30,
                    publish=publish,
                    settings=Settings(
                        api_key="fixture",
                        agent_env_url="http://unused-manager.example",
                        mcp_servers=(config(),),
                    ),
                )
                job = web_worker.Job(worker, str(uuid4()), str(uuid4()))
                result = await job.execute(
                    {
                        "kind": "task",
                        "task": "Use the external service",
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
                assert result["status"] == "completed", result["error"]
                assert result["final_text"] == "done" and not result["artifacts"]
                assert state.calls == ["web verified"] and provider.closed
                assert job.sandbox.sandbox_id is None and job.sandbox.closed
                assert any(queue == "event" for queue, _ in published)
                assert TOKEN not in (job.directory / "events.jsonl").read_text()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "decision,read_only,approvals", [("allow", True, 0), ("allow", False, 1), ("deny", True, 0)]
)
def test_external_tools_share_runtime_policy_and_approval(
    monkeypatch, tmp_path, decision, read_only, approvals
):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            registry = await register_mcp_tools(
                coding_tools(), (config(read_only=("echo",) if read_only else ()),)
            )
            approval = Approval(True)
            provider = FakeProvider(
                response(call(NAME, {"value": "verified"})), response(text="done")
            )
            policy = PermissionService(host_rules=(PermissionRule(NAME, decision),))
            engine = build_engine(
                provider, registry, approval, permissions=policy, include_global_instructions=False
            )
            result = await engine.submit(
                Session(tmp_path), TaskIntent("Use the external tool", RunConfig())
            )
            assert result.status == "completed", result.error
            assert len(approval.requests) == approvals
            assert state.calls == ([] if decision == "deny" else ["verified"])
            tool_result = json.loads(provider.requests[-1].messages[-1].content)
            assert tool_result["status"] == ("denied" if decision == "deny" else "ok")
            events = Path(result.log_path).read_text()
            assert TOKEN not in events
            started = next(
                json.loads(line)
                for line in events.splitlines()
                if json.loads(line)["type"] == "run.started"
            )
            assert started["data"]["tool_sources"][0]["name"] == NAME
            with pytest.raises(ValueError, match="frozen"):
                registry.register(
                    MCPTool(MCPClient(config()), (await MCPClient(config()).discover())[0])
                )

    asyncio.run(scenario())


def test_plan_and_bad_arguments_do_not_send_calls(monkeypatch, tmp_path):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            for mode, arguments, status in (
                ("plan", {"value": "x"}, "denied"),
                ("execute", {"value": 1}, "error"),
            ):
                folder = tmp_path / mode
                folder.mkdir()
                registry = await register_mcp_tools(coding_tools(), (config(),))
                provider = FakeProvider(response(call(NAME, arguments)), response(text="done"))
                approval = Approval()
                engine = build_engine(
                    provider, registry, approval, include_global_instructions=False
                )
                result = await engine.submit(
                    Session(folder), TaskIntent("test", RunConfig(), mode=mode)
                )
                assert result.status == "completed"
                assert json.loads(provider.requests[-1].messages[-1].content)["status"] == status
                assert not approval.requests and not state.calls

    asyncio.run(scenario())


def test_definition_change_and_name_collision_fail_before_execution(monkeypatch):
    async def scenario():
        async with service(monkeypatch) as (state, mcp, echo):
            client = MCPClient(config())
            (definition,) = await client.discover()
            mcp.remove_tool("echo")
            mcp.add_tool(echo, description="Changed description")
            with pytest.raises(ToolError) as caught:
                await client.call(definition, {"value": "x"}, read_only=True)
            assert caught.value.code == "mcp_capabilities_changed" and not state.calls
            registry = await register_mcp_tools(coding_tools(), (config(),))
            with pytest.raises(ValueError, match="collision"):
                await register_mcp_tools(registry, (config(),))

    asyncio.run(scenario())


def test_tool_failure_is_reported_as_error_not_success(monkeypatch):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            client = MCPClient(config())
            (definition,) = await client.discover()
            state.failure = True
            with pytest.raises(ToolError) as caught:
                await client.call(definition, {"value": "x"}, read_only=True)
            assert caught.value.code == "mcp_tool_error"
            assert "private business" not in str(caught.value)
            assert state.calls == ["x"]

    asyncio.run(scenario())


@pytest.mark.parametrize("read_only", [True, False])
def test_timeout_does_not_replay_and_closes_connections(monkeypatch, read_only):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            client = MCPClient(config(timeout_s=0.1))
            (definition,) = await client.discover()
            state.delay = 1
            with pytest.raises(ToolError) as caught:
                await client.call(definition, {"value": "once"}, read_only=read_only)
            assert caught.value.code == ("mcp_timeout" if read_only else "mcp_outcome_unknown")
            assert isinstance(caught.value, ExecutionError) == (not read_only)
            assert state.calls == ["once"]
            assert all(http.is_closed for http in state.clients)
            state.delay = 0
            assert (await client.call(definition, {"value": "next"}, read_only=True))[
                "structured"
            ] == {"value": "next"}
            assert state.calls == ["once", "next"]

    asyncio.run(scenario())


@pytest.mark.parametrize("read_only", [True, False])
def test_cancellation_does_not_replay_and_closes_connections(monkeypatch, read_only):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            client = MCPClient(config())
            (definition,) = await client.discover()
            state.delay = 5
            task = asyncio.create_task(
                client.call(definition, {"value": "once"}, read_only=read_only)
            )
            await state.entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError if read_only else ExecutionError):
                await task
            assert state.calls == ["once"] and all(http.is_closed for http in state.clients)

    asyncio.run(scenario())


def test_authentication_failure_and_disconnection_are_sanitized(monkeypatch):
    clients = []

    def factory(headers=None, timeout=None, auth=None):
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(401)), headers=headers
        )
        clients.append(http)
        return http

    monkeypatch.setattr(module, "_http_client", factory)
    with pytest.raises(MCPError) as caught:
        asyncio.run(MCPClient(config()).discover())
    assert caught.value.code == "mcp_auth" and TOKEN not in str(caught.value)
    assert all(http.is_closed for http in clients)


def test_unavailable_transport_does_not_leave_an_open_client(monkeypatch):
    clients = []

    def fail(request):
        raise httpx.ConnectError("private transport detail", request=request)

    def factory(headers=None, timeout=None, auth=None):
        http = httpx.AsyncClient(transport=httpx.MockTransport(fail), headers=headers)
        clients.append(http)
        return http

    monkeypatch.setattr(module, "_http_client", factory)
    with pytest.raises(MCPError) as caught:
        asyncio.run(MCPClient(config()).discover())
    assert caught.value.code == "mcp_unavailable"
    assert "private transport" not in str(caught.value) and all(http.is_closed for http in clients)


def test_discovery_rejects_missing_tool_pagination_loops_and_invalid_schema():
    good = ProtocolTool(name="echo", description="Echo", inputSchema={"type": "object"})

    class Pages:
        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=[good] if cursor is None else [], nextCursor="same")

    with pytest.raises(MCPError):
        asyncio.run(MCPClient(config())._list(Pages()))
    for schema in (
        {"type": "string"},
        {"type": "object", "properties": {"value": {"type": "not-a-type"}}},
    ):
        with pytest.raises(MCPError):
            Definition.from_tool(ProtocolTool(name="bad", description="Bad", inputSchema=schema))


def test_response_stream_limit_is_enforced():
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * (module.MAX_RESPONSE + 1)

    async def scenario():
        with pytest.raises(MCPError) as caught:
            async for _ in module._BoundedStream(Stream()):
                pass
        assert caught.value.code == "mcp_response_limit"

    asyncio.run(scenario())


def test_large_protocol_response_fails_without_leaking_resources(monkeypatch):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            client = MCPClient(config())
            (definition,) = await client.discover()
            monkeypatch.setattr(module, "MAX_RESPONSE", 2048)
            with pytest.raises(ToolError) as caught:
                await client.call(definition, {"value": "x" * 5000}, read_only=True)
            assert caught.value.code == "mcp_response_limit"
            assert len(state.calls) == 1 and all(http.is_closed for http in state.clients)

    asyncio.run(scenario())


def test_external_approval_preview_identifies_server_and_arguments(monkeypatch):
    async def scenario():
        async with service(monkeypatch):
            client = MCPClient(config(read_only=()))
            (definition,) = await client.discover()
            tool = MCPTool(client, definition)
            prepared = await tool.prepare({"value": "review this"}, None)
            assert "fixture" in prepared.preview and "review this" in prepared.preview
            assert "outside the task sandbox" in prepared.preview and tool.requires_approval

    asyncio.run(scenario())


def test_schema_references_cannot_create_additional_network_requests():
    for schema in (
        {"type": "object", "$ref": "https://untrusted.example/schema"},
        {"type": "object", "$id": "https://untrusted.example/root", "$ref": "#/properties/value"},
    ):
        with pytest.raises(MCPError) as caught:
            Definition.from_tool(ProtocolTool(name="bad", description="Bad", inputSchema=schema))
        assert caught.value.code == "mcp_schema"
    with pytest.raises(MCPError):
        Definition.from_tool(
            ProtocolTool(
                name="bad",
                description="Bad",
                inputSchema={"type": "object"},
                outputSchema={"type": "object", "$ref": "https://untrusted.example/schema"},
            )
        )


def test_approval_rejection_never_calls_external_tool(monkeypatch, tmp_path):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            registry = await register_mcp_tools(coding_tools(), (config(read_only=()),))
            approval = Approval(False)
            provider = FakeProvider(
                response(call(NAME, {"value": "denied"})), response(text="denied")
            )
            engine = build_engine(provider, registry, approval, include_global_instructions=False)
            result = await engine.submit(Session(tmp_path), TaskIntent("test", RunConfig()))
            assert result.status == "completed" and not state.calls and len(approval.requests) == 1

    asyncio.run(scenario())


def test_unknown_mutation_outcome_stops_model_loop_and_session(monkeypatch, tmp_path):
    async def scenario():
        async with service(monkeypatch) as (state, _, _):
            registry = await register_mcp_tools(
                coding_tools(), (config(read_only=(), timeout_s=0.1),)
            )
            state.delay = 1
            provider = FakeProvider(response(call(NAME, {"value": "once"})))
            engine = build_engine(
                provider, registry, Approval(True), include_global_instructions=False
            )
            session = Session(tmp_path)
            result = await engine.submit(session, TaskIntent("test", RunConfig()))
            assert result.stop_reason == "mcp_outcome_unknown" and not session.usable
            assert len(provider.requests) == 1 and state.calls == ["once"]

    asyncio.run(scenario())
