"""Workspace interchangeability, file commit boundaries and resource ownership."""

import asyncio
import hashlib
import json
import os
import sys

import httpx
import pytest
from helpers import Approval, FakeProvider, MemorySink, call, response
from test_agent_env import MANAGER, AgentEnvFixture

from omniassistant.bootstrap import build_engine
from omniassistant.contracts.requests import CompactIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.contracts.workspace import CommandOutput
from omniassistant.errors import ExecutionError, ModelError, ToolError
from omniassistant.events import RunEvents
from omniassistant.services.workspace.agent_env import AgentEnvWorkspace
from omniassistant.services.workspace.evaluation import EvaluationWorkspace
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


@pytest.mark.parametrize("environment", ["local", "sandbox", "evaluation"])
def test_same_tools_read_search_write_command_and_close(tmp_path, environment, monkeypatch):
    source = tmp_path / "sample.txt"
    source.write_bytes(b"original")
    api = AgentEnvFixture()
    approvals = Approval()
    docker_calls = []
    created = []

    def edit(request):
        read, search = [json.loads(m.content)["content"] for m in request.messages[-2:]]
        assert read["text"] == "1: original"
        assert search["matches"][0]["path"] == "sample.txt"
        return response(
            call(
                "write_file",
                {
                    "path": "sample.txt",
                    "content": "verified",
                    "expected_hash": read["sha256"],
                },
            )
        )

    def report(request):
        output = json.loads(request.messages[-1].content)["content"]
        assert "stdout" in output, request.messages[-1].content
        assert output["stdout"].strip() == "verified"
        return response(text="Verified")

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(api.reply)) as client:

            def factory(session, events):
                if environment == "sandbox":
                    workspace = AgentEnvWorkspace(
                        MANAGER,
                        tmp_path,
                        events,
                        ("sample.txt",),
                        ("sample.txt",),
                        manager_token="manager-secret",
                        client=client,
                    )
                elif environment == "evaluation":
                    workspace = EvaluationWorkspace(tmp_path, "fixture-image")

                    async def docker(argv, cwd, timeout_s, output_limit):
                        docker_calls.append(argv)
                        assert argv[:3] == ["docker", "run", "--rm"]
                        assert argv[argv.index("--network") + 1] == "none"
                        assert argv[argv.index("--workdir") + 1] == "/workspace"
                        assert argv[argv.index("--mount") + 1].endswith(
                            f"src={tmp_path},dst=/workspace"
                        )
                        return CommandOutput(0, source.read_bytes(), b"")

                    async def remove(argv, *args):
                        docker_calls.append(argv)
                        assert argv[:3] == ["docker", "rm", "-f"]
                        return CommandOutput(0, b"", b"")

                    monkeypatch.setattr(workspace.local.runner, "run", docker)
                    monkeypatch.setattr(workspace._control, "run", remove)
                else:
                    workspace = LocalWorkspace(tmp_path)
                created.append(workspace)
                return workspace

            provider = FakeProvider(
                response(
                    call("read_file", {"path": "sample.txt"}, "read"),
                    call("search_code", {"pattern": "original"}, "search"),
                ),
                edit,
                response(call("execute_command", {"argv": ["cat", "sample.txt"]})),
                report,
            )
            engine = build_engine(provider, coding_tools(), approvals, execution_factory=factory)
            return await engine.submit(
                Session(tmp_path), TaskIntent("Edit and verify", RunConfig())
            )

    result = asyncio.run(scenario())
    assert result.status == "completed", result.error
    assert [request.tool_name for request in approvals.requests] == [
        "write_file",
        "execute_command",
    ]
    if environment == "sandbox":
        assert source.read_bytes() == b"original"
        assert api.files["sample.txt"] == b"verified"
        assert created[0].closed
    else:
        assert source.read_bytes() == b"verified"
        assert result.export_path is None
    if environment == "evaluation":
        assert docker_calls[-1][3] == docker_calls[0][docker_calls[0].index("--name") + 1]
        assert created[0]._closed
    if environment == "local":
        assert created[0].closed


def test_local_commit_rechecks_after_staging_and_keeps_user_edit(tmp_path, monkeypatch):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"original")
    chmod = os.chmod

    def changed_during_staging(*args):
        chmod(*args)
        path.write_bytes(b"user edit")

    monkeypatch.setattr(os, "chmod", changed_during_staging)

    async def scenario():
        workspace = LocalWorkspace(tmp_path)
        try:
            with pytest.raises(ToolError, match="current file"):
                await workspace.write(
                    "sample.txt",
                    b"agent edit",
                    expected_hash=hashlib.sha256(b"original").hexdigest(),
                    limit=1024,
                )
        finally:
            await workspace.close()

    asyncio.run(scenario())
    assert path.read_bytes() == b"user edit"
    assert not list(tmp_path.glob(".omni-write-*"))


def test_local_listing_is_bounded_and_does_not_escape_symlinks(tmp_path, monkeypatch):
    from omniassistant.services.workspace import local

    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/secret").write_text("hidden")
    outside = tmp_path.parent / (tmp_path.name + "-outside")
    outside.mkdir()
    (outside / "private").write_text("outside")
    (tmp_path / "escape").symlink_to(outside, target_is_directory=True)
    (tmp_path / "escape-file").symlink_to(outside / "private")
    for name in ("a", "b", "c"):
        (tmp_path / name).write_text(name)
    monkeypatch.setattr(local, "LIST_LIMIT", 2)

    async def scenario():
        workspace = LocalWorkspace(tmp_path)
        try:
            paths, truncated = await workspace.files(".")
            assert paths == ["a", "b"] and truncated
            with pytest.raises(ToolError, match="escapes"):
                await workspace.read("escape-file", 100)
        finally:
            await workspace.close()
        assert (tmp_path / "a").exists()
        with pytest.raises(ExecutionError, match="closed"):
            await workspace.read("a", 100)

    asyncio.run(scenario())


def test_local_exists_does_not_hide_permission_errors(tmp_path, monkeypatch):
    from pathlib import Path

    workspace = LocalWorkspace(tmp_path)
    original = Path.stat

    def denied(path, *args, **kwargs):
        if path.name == "denied":
            raise PermissionError("Permission denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied)
    with pytest.raises(PermissionError):
        asyncio.run(workspace.exists("denied"))
    asyncio.run(workspace.close())


def test_remote_unavailable_file_is_not_treated_as_absent(tmp_path):
    api = AgentEnvFixture()
    api.files["sample.txt"] = b"original"

    def unavailable(request):
        if request.method == "GET" and request.url.path == "/files/sample.txt":
            return httpx.Response(404)
        return api.reply(request)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as client:
            workspace = AgentEnvWorkspace(
                MANAGER,
                tmp_path,
                RunEvents(MemorySink(), "s", "r"),
                manager_token="manager-secret",
                client=client,
            )
            try:
                with pytest.raises(ToolError, match="Cannot confirm"):
                    await workspace.read_for_write("sample.txt", 100)
            finally:
                await workspace.close()

    asyncio.run(scenario())
    assert api.files["sample.txt"] == b"original"


@pytest.mark.parametrize("ending", ["completed", "limited", "failed", "cancelled", "compact"])
def test_engine_closes_explicit_workspace_on_every_exit(tmp_path, ending):
    workspaces = []

    class Provider(FakeProvider):
        async def complete(self, request):
            if ending == "cancelled":
                raise asyncio.CancelledError
            return await super().complete(request)

    def factory(session, events):
        workspace = LocalWorkspace(session.workspace)
        workspaces.append(workspace)
        return workspace

    error = ModelError("fixture", "Model failed")
    provider = Provider(
        error
        if ending in {"failed", "compact"}
        else response(text="Done", finish="length" if ending == "limited" else "stop")
    )
    engine = build_engine(provider, coding_tools(), Approval(), execution_factory=factory)
    intent = (
        CompactIntent("focus", RunConfig())
        if ending == "compact"
        else TaskIntent("task", RunConfig())
    )
    result = asyncio.run(
        engine.compact(Session(tmp_path), intent)
        if ending == "compact"
        else engine.submit(Session(tmp_path), intent)
    )
    assert result.status == ("failed" if ending == "compact" else ending)
    assert workspaces[0].closed


def test_local_command_timeout_and_close_reap_owned_process(tmp_path):
    async def scenario():
        workspace = LocalWorkspace(tmp_path)
        program = "import os,time; open('pid','w').write(str(os.getpid())); time.sleep(30)"
        with pytest.raises(TimeoutError):
            await workspace.command([sys.executable, "-c", program], ".", 0.3, 100)
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "pid").read_text()), 0)
        task = asyncio.create_task(workspace.command([sys.executable, "-c", program], ".", 30, 100))
        (tmp_path / "pid").unlink()
        async with asyncio.timeout(3):
            while not (tmp_path / "pid").exists():
                await asyncio.sleep(0.01)
        await workspace.close()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "pid").read_text()), 0)
        await workspace.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_evaluation_cleans_container_after_failure_or_cancellation(tmp_path, monkeypatch, cancel):
    calls = []

    async def scenario():
        workspace = EvaluationWorkspace(tmp_path)
        entered = asyncio.Event()

        async def command(*args):
            entered.set()
            if cancel:
                await asyncio.Future()
            raise TimeoutError

        async def remove(argv, *args):
            calls.append(argv)
            return CommandOutput(0, b"", b"")

        monkeypatch.setattr(workspace.local.runner, "run", command)
        monkeypatch.setattr(workspace._control, "run", remove)
        task = asyncio.create_task(workspace.command(["sleep", "30"], ".", 1, 100))
        await entered.wait()
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await task
        await workspace.close()
        assert not workspace._containers

    asyncio.run(scenario())
    assert len(calls) == 1 and calls[0][:3] == ["docker", "rm", "-f"]


def test_evaluation_cleanup_failure_blocks_further_commands(tmp_path, monkeypatch):
    async def scenario():
        workspace = EvaluationWorkspace(tmp_path)

        async def command(*args):
            return CommandOutput(0, b"ok", b"")

        async def unavailable(*args):
            return CommandOutput(1, b"", b"daemon unavailable")

        monkeypatch.setattr(workspace.local.runner, "run", command)
        monkeypatch.setattr(workspace._control, "run", unavailable)
        with pytest.raises(ExecutionError, match="deletion"):
            await workspace.command(["noop"], ".", 1, 100)
        with pytest.raises(ExecutionError, match="cannot continue"):
            await workspace.command(["noop"], ".", 1, 100)
        with pytest.raises(ExecutionError, match="deletion"):
            await workspace.close()

    asyncio.run(scenario())


@pytest.mark.skipif(
    os.getenv("OMNI_WORKSPACE_DOCKER_TEST") != "1",
    reason="Real Docker workspace acceptance is opt-in",
)
def test_real_docker_command_sees_and_changes_the_same_checkout(tmp_path):
    async def scenario():
        workspace = EvaluationWorkspace(tmp_path, os.getenv("OMNI_EVAL_IMAGE", "python:3.12"))
        try:
            await workspace.write("sample.txt", b"original", expected_hash=None, limit=1024)
            output = await workspace.command(
                [
                    "python",
                    "-c",
                    "from pathlib import Path; "
                    "p=Path('sample.txt'); assert p.read_text()=='original'; "
                    "p.write_text('verified'); print(p.read_text())",
                ],
                ".",
                60,
                1024,
            )
            assert output.exit_code == 0, output.stderr
            assert output.stdout.strip() == b"verified"
            assert await workspace.read("sample.txt", 1024) == b"verified"
            assert not workspace._containers
        finally:
            await workspace.close()
        assert (tmp_path / "sample.txt").read_text() == "verified"

    asyncio.run(scenario())
