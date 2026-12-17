import asyncio
import base64
import json
from pathlib import Path

import httpx
import pytest
from helpers import Approval, FakeProvider, MemorySink, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import ExecutionError
from omniassistant.events import RunEvents
from omniassistant.services.workspace.agent_env import AgentEnvWorkspace, transfer_paths
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools

SANDBOX = "1" * 32
JOB = "2" * 32
MANAGER = "https://manager.example"
WORKER = "http://worker.example"


class AgentEnvFixture:
    """HTTP doubles for the actual manager and worker contracts."""

    def __init__(self):
        self.files = {}
        self.requests = []
        self.submissions = []
        self.cursor_lost = False
        self.reject_delete = False

    def reply(self, request):
        method, path = request.method, request.url.path
        self.requests.append((method, request.url.host, path))
        if request.url.host == "manager.example":
            assert request.headers["authorization"] == "Bearer manager-secret"
            if path == "/v1/sandboxes":
                assert json.loads(request.content) == {"template": "linux"}
                return httpx.Response(201, json={"id": SANDBOX, "status": "pending"})
            if path == f"/v1/sandboxes/{SANDBOX}/route":
                assert method == "POST"
                return httpx.Response(
                    200,
                    json={
                        "base_url": WORKER,
                        "token": "worker-secret",
                        "expires_at": "ignored",
                    },
                )
            assert path == f"/v1/sandboxes/{SANDBOX}"
            if method == "GET":
                return httpx.Response(200, json={"id": SANDBOX, "status": "ready"})
            assert method == "DELETE"
            return httpx.Response(500 if self.reject_delete else 204)

        assert request.url.host == "worker.example"
        assert request.headers["authorization"] == "Bearer worker-secret"
        if path.startswith("/files/"):
            name = path.removeprefix("/files/")
            if method == "PUT":
                self.files[name] = request.content
                return httpx.Response(204)
            return (
                httpx.Response(200, content=self.files[name])
                if name in self.files
                else (httpx.Response(404))
            )
        if path == "/execs":
            self.submissions.append(json.loads(request.content))
            return httpx.Response(201, json={"id": JOB})
        if method == "DELETE":
            assert path == f"/execs/{JOB}"
            return httpx.Response(204)
        assert path == f"/execs/{JOB}/events"
        assert request.url.params["after"] == "0"
        if self.cursor_lost:
            return httpx.Response(410)
        if self.submissions[-1]["argv"][0] == "find":
            data = b"".join(b"./" + name.encode() + b"\0" for name in self.files)
        else:
            data = b"verified\n"
        frames = [
            {"seq": 1, "kind": "stdout", "data": base64.b64encode(data).decode()},
            {"seq": 2, "kind": "exit"},
        ]
        return httpx.Response(200, text="".join(json.dumps(frame) + "\n" for frame in frames))


def test_run_reads_writes_searches_and_runs_in_same_workspace(tmp_path):
    source = tmp_path / "src" / "sample #.txt"
    source.parent.mkdir()
    source.write_text("before\n")
    api = AgentEnvFixture()
    approvals = Approval()
    name = "src/sample #.txt"

    def write(request):
        read = json.loads(request.messages[-2].content)
        search = json.loads(request.messages[-1].content)
        assert search["content"]["matches"][0]["path"] == name
        return response(
            call(
                "write_file",
                {
                    "path": name,
                    "content": "after\n",
                    "expected_hash": read["content"]["sha256"],
                },
            )
        )

    def report(request):
        assert json.loads(request.messages[-1].content)["content"]["stdout"] == "verified\n"
        return response(text="Verified.")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.reply)) as client:
            provider = FakeProvider(
                response(
                    call("read_file", {"path": name}, "read"),
                    call("search_code", {"pattern": "before"}, "search"),
                ),
                write,
                response(call("execute_command", {"argv": ["test-tool"], "cwd": "src"})),
                report,
            )

            def factory(session, events):
                return AgentEnvWorkspace(
                    MANAGER,
                    session.workspace,
                    events,
                    (name,),
                    (name,),
                    manager_token="manager-secret",
                    client=client,
                )

            runtime = build_engine(
                provider,
                coding_tools(),
                approvals,
                execution_factory=factory,
            )
            return await runtime.submit(
                Session(tmp_path), TaskIntent("Edit the test file", RunConfig())
            )

    result = asyncio.run(scenario())
    assert (result.status, result.stop_reason) == ("completed", "stop"), result.error
    assert Path(result.export_path, name).read_text() == "after\n"
    assert source.read_text() == "before\n"
    assert len([request for request in api.requests if request[2] == "/v1/sandboxes"]) == 1
    assert api.requests[-1] == ("DELETE", "manager.example", f"/v1/sandboxes/{SANDBOX}")
    assert api.submissions[-1] == {"argv": ["test-tool"], "cwd": "src", "timeout_seconds": 28}
    assert [request.tool_name for request in approvals.requests] == [
        "write_file",
        "execute_command",
    ]
    assert all("Environment: sandbox" in request.preview for request in approvals.requests)
    log = Path(result.log_path).read_text()
    assert "worker-secret" not in log and "manager-secret" not in log
    assert "sandbox.closed" in log


def test_worker_start_failure_allows_another_client_in_same_sandbox(tmp_path):
    api = AgentEnvFixture()

    def handler(request):
        if request.url.path == "/execs" and json.loads(request.content)["argv"][0] == "curl":
            return httpx.Response(422, text="cannot start process")
        return api.reply(request)

    def retry(request):
        failed = json.loads(request.messages[-1].content)
        assert failed["error_code"] == "command_start_failed"
        assert "No connection to the target was attempted" in failed["content"]["message"]
        return response(
            call("execute_command", {"argv": ["wget", "-O", "-", "https://example.org"]})
        )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            runtime = build_engine(
                FakeProvider(
                    response(call("execute_command", {"argv": ["curl", "https://example.org"]})),
                    retry,
                    response(text="Done."),
                ),
                coding_tools(),
                Approval(),
                execution_factory=lambda session, events: AgentEnvWorkspace(
                    MANAGER,
                    session.workspace,
                    events,
                    manager_token="manager-secret",
                    client=client,
                ),
            )
            return await runtime.submit(
                Session(tmp_path), TaskIntent("Fetch the page", RunConfig())
            )

    result = asyncio.run(scenario())
    assert result.status == "completed", result.error
    assert api.submissions[-1]["argv"][0] == "wget"
    assert api.requests.count(("POST", "manager.example", "/v1/sandboxes")) == 1


@pytest.mark.parametrize("result_code", ["sandbox_command_unknown", "sandbox_cleanup"])
def test_uncertain_command_or_cleanup_fails_run(tmp_path, result_code):
    api = AgentEnvFixture()
    api.cursor_lost = result_code == "sandbox_command_unknown"
    api.reject_delete = result_code == "sandbox_cleanup"

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.reply)) as client:
            runtime = build_engine(
                FakeProvider(
                    response(call("execute_command", {"argv": ["noop"]})), response(text="Done.")
                ),
                coding_tools(),
                Approval(),
                execution_factory=lambda session, events: AgentEnvWorkspace(
                    MANAGER,
                    session.workspace,
                    events,
                    manager_token="manager-secret",
                    client=client,
                ),
            )
            return await runtime.submit(Session(tmp_path), TaskIntent("Run a command", RunConfig()))

    result = asyncio.run(scenario())
    assert (result.status, result.stop_reason) == ("failed", result_code)
    assert len(api.submissions) == 1
    assert api.requests[-1] == ("DELETE", "manager.example", f"/v1/sandboxes/{SANDBOX}")
    if api.cursor_lost:
        assert ("DELETE", "worker.example", f"/execs/{JOB}") in api.requests


def test_denied_command_never_creates_sandbox(tmp_path):
    api = AgentEnvFixture()

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.reply)) as client:
            runtime = build_engine(
                FakeProvider(
                    response(call("execute_command", {"argv": ["noop"]})), response(text="Denied.")
                ),
                coding_tools(),
                Approval(False),
                execution_factory=lambda session, events: AgentEnvWorkspace(
                    MANAGER,
                    session.workspace,
                    events,
                    manager_token="manager-secret",
                    client=client,
                ),
            )
            return await runtime.submit(
                Session(tmp_path), TaskIntent("Do not execute", RunConfig())
            )

    assert asyncio.run(scenario()).status == "completed"
    assert api.requests == []


def test_cancelling_worker_event_read_requests_cancel_and_release(tmp_path):
    api = AgentEnvFixture()

    async def scenario():
        entered = asyncio.Event()

        async def handler(request):
            if request.url.path.endswith("/events"):
                entered.set()
                await asyncio.Future()
            return api.reply(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            workspace = AgentEnvWorkspace(
                MANAGER,
                tmp_path,
                RunEvents(MemorySink(), "s", "r"),
                manager_token="manager-secret",
                client=client,
            )
            task = asyncio.create_task(workspace.command(["noop"], ".", 30, 100))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            with pytest.raises(ExecutionError, match="cannot continue"):
                await workspace.command(["noop"], ".", 30, 100)
            await workspace.close()
            await workspace.close()

    asyncio.run(scenario())
    assert ("DELETE", "worker.example", f"/execs/{JOB}") in api.requests
    assert api.requests.count(("DELETE", "manager.example", f"/v1/sandboxes/{SANDBOX}")) == 1


def test_worker_deadline_is_a_tool_timeout_with_confirmed_exit(tmp_path):
    api = AgentEnvFixture()

    def handler(request):
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200,
                text='{"seq":1,"kind":"context deadline exceeded"}\n'
                '{"seq":2,"kind":"exit","exit_code":-1}\n',
            )
        return api.reply(request)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:

            def finish(request):
                assert json.loads(request.messages[-1].content)["status"] == "timeout"
                return response(text="Timed out.")

            runtime = build_engine(
                FakeProvider(response(call("execute_command", {"argv": ["noop"]})), finish),
                coding_tools(),
                Approval(),
                execution_factory=lambda session, events: AgentEnvWorkspace(
                    MANAGER,
                    session.workspace,
                    events,
                    manager_token="manager-secret",
                    client=client,
                ),
            )
            return await runtime.submit(Session(tmp_path), TaskIntent("Run a command", RunConfig()))

    assert asyncio.run(scenario()).status == "completed"
    assert ("DELETE", "worker.example", f"/execs/{JOB}") not in api.requests


def test_worker_deadline_fires_before_local_timeout_and_keeps_sandbox(tmp_path):
    api = AgentEnvFixture()
    streams = []

    def handler(request):
        if request.url.path.endswith("/events"):
            streams.append(request)
            if len(streams) == 1:
                return httpx.Response(
                    200,
                    text='{"seq":1,"kind":"context deadline exceeded"}\n'
                    '{"seq":2,"kind":"exit","exit_code":-1}\n',
                )
        return api.reply(request)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            workspace = AgentEnvWorkspace(
                MANAGER,
                tmp_path,
                RunEvents(MemorySink(), "s", "r"),
                manager_token="manager-secret",
                client=client,
            )
            with pytest.raises(TimeoutError):
                await workspace.command(["noop"], ".", 30, 100)
            assert api.submissions[0]["timeout_seconds"] < 30
            output = await workspace.command(["noop"], ".", 30, 100)
            assert output.exit_code == 0 and output.stdout == b"verified\n"
            await workspace.close()

    asyncio.run(scenario())
    assert ("DELETE", "worker.example", f"/execs/{JOB}") not in api.requests


def test_unavailable_manager_cannot_trigger_local_command(tmp_path):
    target = tmp_path / "must-not-exist"

    def offline(request):
        raise httpx.ConnectError("Manager unavailable", request=request)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(offline)) as client:
            runtime = build_engine(
                FakeProvider(response(call("execute_command", {"argv": ["touch", str(target)]}))),
                coding_tools(),
                Approval(),
                execution_factory=lambda session, events: AgentEnvWorkspace(
                    MANAGER,
                    session.workspace,
                    events,
                    client=client,
                ),
            )
            return await runtime.submit(Session(tmp_path), TaskIntent("Run a command", RunConfig()))

    result = asyncio.run(scenario())
    assert (result.status, result.stop_reason) == ("failed", "sandbox_startup")
    assert not target.exists()


@pytest.mark.parametrize("path", [".env", "src/.env.local", "../outside", ".git/config", "/root"])
def test_transfer_rejects_sensitive_or_outside_paths(path):
    with pytest.raises(ValueError):
        transfer_paths([path])


@pytest.mark.parametrize("listing_fails", [False, True])
def test_export_confirms_missing_file_or_reports_infrastructure_error(tmp_path, listing_fails):
    api = AgentEnvFixture()
    api.cursor_lost = listing_fails

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.reply)) as client:
            runtime = build_engine(
                FakeProvider(
                    response(call("read_file", {"path": "absent"})), response(text="Done")
                ),
                coding_tools(),
                Approval(),
                execution_factory=lambda session, events: AgentEnvWorkspace(
                    MANAGER,
                    session.workspace,
                    events,
                    exports=("absent",),
                    manager_token="manager-secret",
                    client=client,
                ),
            )
            return await runtime.submit(Session(tmp_path), TaskIntent("Provide file", RunConfig()))

    result = asyncio.run(scenario())
    assert result.status == "failed"
    assert result.stop_reason == (
        "sandbox_command_unknown" if listing_fails else "missing_deliverable"
    )
