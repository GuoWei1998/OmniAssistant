import asyncio
import hashlib
import json

import pytest

from omniassistant.entrypoints.web_worker import Job
from omniassistant.infrastructure.transport.worker_protocol import (
    public_event,
    redact,
    run_lock,
    save,
    verify_snapshot,
)


def test_snapshot_byte_integrity(tmp_path):
    (tmp_path / "code.py").write_bytes(b"code")
    item = {"path": "code.py", "size": 4, "sha256": hashlib.sha256(b"code").hexdigest()}
    assert verify_snapshot(tmp_path, [item]) == ("code.py",)
    (tmp_path / "code.py").write_bytes(b"evil")
    with pytest.raises(ValueError, match="integrity"):
        verify_snapshot(tmp_path, [item])


def test_private_payloads_never_project():
    assert public_event({"type": "model.requested", "data": {"request": "private"}}) is None
    e = {
        "type": "tool.finished",
        "data": {"call_id": "x", "content": {"text": "private", "exit_code": 1}},
    }
    assert public_event(e)["data"] == {"call_id": "x", "exit_code": 1, "step": None}
    assert "secret" not in redact("api_key=secret")


def test_replay_skips_torn_tail_and_uses_stable_numbers(tmp_path):
    class Sink:
        private = tmp_path
        calls = []

        async def publish(self, queue, body):
            self.calls.append(body)

    sink = Sink()
    job = Job(sink, "one", "attempt")
    with run_lock(job.directory) as owned, run_lock(job.directory) as duplicate:
        assert owned and not duplicate
        log = job.directory / "events.jsonl"
        line = json.dumps({"type": "step.started", "data": {}}) + "\n"
        log.write_text(line + line[:5])
        asyncio.run(job.project())
        with log.open("a") as f:
            f.write(line[5:])
        asyncio.run(job.project())
        save(job.directory / "receipt.json", {"status": "completed"})
    asyncio.run(Job(sink, "one", "attempt").project())
    assert [b["number"] for b in sink.calls] == [1, 2, 1, 2]


def test_job_uses_guarded_workspace_and_publishes_changed_input(tmp_path, monkeypatch):
    """Exercise Worker control, real Runtime and HTTP sandbox adapter without MQ/DB."""
    from types import SimpleNamespace
    from uuid import uuid4

    import httpx
    from helpers import FakeProvider, call, response
    from test_agent_env import MANAGER, AgentEnvFixture

    from omniassistant.config import Settings
    from omniassistant.entrypoints import web_worker
    from omniassistant.services.workspace import agent_env

    fixture = AgentEnvFixture()
    requests = []
    published = []
    snapshot, session, run = [str(uuid4()) for _ in range(3)]
    root = tmp_path / "snapshots" / snapshot
    root.mkdir(parents=True)
    (root / "sample.txt").write_bytes(b"original")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()

    def handler(request):
        requests.append((request.method, request.url.host, request.url.path))
        if request.url.host == "backend.example":
            if request.url.path.endswith("/control"):
                return httpx.Response(200, json={"allowed": True, "cancelled": False})
            return httpx.Response(200, json={"status": "approved"})
        return fixture.reply(request)

    def edit(request):
        data = json.loads(request.messages[-1].content)["content"]
        return response(
            call(
                "write_file",
                {
                    "path": "sample.txt",
                    "content": "verified",
                    "expected_hash": data["sha256"],
                },
            )
        )

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(
        response(call("read_file", {"path": "sample.txt"})),
        edit,
        response(call("read_file", {"path": "sample.txt"})),
        response(text="Verified"),
    )
    monkeypatch.setattr(web_worker, "DeepSeekProvider", lambda *args, **kwargs: provider)

    async def publish(queue, body):
        published.append((queue, body))

    async def scenario():
        original = httpx.AsyncClient
        async with original(
            base_url="https://backend.example", transport=httpx.MockTransport(handler)
        ) as api:
            remote = original(transport=httpx.MockTransport(handler))
            monkeypatch.setattr(agent_env.httpx, "AsyncClient", lambda **kwargs: remote)
            worker = SimpleNamespace(
                api=api,
                private=tmp_path / "private",
                snapshots=tmp_path / "snapshots",
                artifacts=artifacts,
                approval_timeout=30,
                publish=publish,
                settings=Settings(
                    api_key="fixture", agent_env_url=MANAGER, agent_env_token="manager-secret"
                ),
            )
            job = Job(worker, run, str(uuid4()))
            job.directory.mkdir(parents=True)
            result = await job.execute(
                {
                    "kind": "task",
                    "task": "Edit and verify",
                    "session_id": session,
                    "snapshot_id": snapshot,
                    "exports": [],
                    "manifest": [
                        {
                            "path": "sample.txt",
                            "size": 8,
                            "sha256": hashlib.sha256(b"original").hexdigest(),
                        }
                    ],
                    "config": {
                        "model_id": "deepseek-flash",
                        "default_limit": 200000,
                        "context_window": 1000000,
                    },
                }
            )
            assert job.sandbox.closed and remote.is_closed
            await job.project()
            return result

    result = asyncio.run(scenario())
    assert result["status"] == "completed", result["error"]
    assert result["artifacts"][0]["path"] == "sample.txt"
    assert (artifacts / run / "sample.txt").read_bytes() == b"verified"
    assert (root / "sample.txt").read_bytes() == b"original"
    assert any(queue == "approval" for queue, _ in published)
    assert any(queue == "event" for queue, _ in published)
    uploads = [
        i
        for i, item in enumerate(requests)
        if item == ("PUT", "worker.example", "/files/sample.txt")
    ]
    assert len(uploads) == 2  # Initial upload, then the approved modification.
    for i in uploads:
        assert requests[i - 2] == ("POST", "backend.example", f"/internal/runs/{run}/control")


@pytest.mark.parametrize(
    "claim",
    [
        {"mode": "plan"},
        {"mode": "execute", "confirmed_plan": {"plan_id": "old", "version": 1}},
    ],
)
def test_queued_web_plans_are_rejected_before_model_or_workspace_access(tmp_path, claim):
    from types import SimpleNamespace

    # Deliberately omit provider, settings and workspace: no execution is allowed.
    job = Job(SimpleNamespace(private=tmp_path), "old-plan", "attempt")
    result = asyncio.run(job.execute(claim))
    assert result["status"] == "failed" and result["stop_reason"] == "web_plan_disabled"
    assert result["steps"] == 0 and not result["artifacts"] and job.sandbox is None
    assert not job.directory.exists()
