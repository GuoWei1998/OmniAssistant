"""Opt-in v0.5 integration against an isolated backend, PostgreSQL, Redis and RabbitMQ.

Start the backend with a fresh test database, set OMNI_TEST_BACKEND and the worker
environment, then run this file. DeepSeek and Agent-env are local HTTP fixtures.
"""

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.skipif(
    not os.getenv("OMNI_TEST_BACKEND"), reason="Requires isolated v0.5 service stack"
)


def test_web_task_approval_export_and_replay(tmp_path):
    files = {}
    writes = []
    hold = threading.Event()
    reached = threading.Event()

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, body=b""):
            if isinstance(body, dict):
                body = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if self.path.endswith("/chat/completions"):
                msgs = data["messages"]
                turn = max(i for i, m in enumerate(msgs) if m["role"] == "user")
                calls = sum(m["role"] == "tool" for m in msgs[turn:])
                if "PLAN mode (read-only)" in msgs[0].get("content", ""):
                    message = {
                        "role": "assistant",
                        "content": "计划：将 sample.txt 改为 fixed，并读取验证。",
                    }
                    if not calls:
                        message.update(
                            content="",
                            tool_calls=[
                                {
                                    "id": "plan-read",
                                    "type": "function",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": '{"path":"sample.txt"}',
                                    },
                                }
                            ],
                        )
                    self.respond(
                        200,
                        {
                            "choices": [
                                {
                                    "message": message,
                                    "finish_reason": "tool_calls" if not calls else "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                        },
                    )
                    return
                if "请合并此前摘要和对话" in msgs[-1].get("content", ""):
                    from omniassistant.context.compaction import HEADINGS

                    self.respond(
                        200,
                        {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": "\n".join("## " + h + "\n无" for h in HEADINGS),
                                    },
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                        },
                    )
                    return
                if msgs[-1].get("content") == "Reply hello" or (
                    msgs[turn].get("content") == "Try blocked command" and calls
                ):
                    self.respond(
                        200,
                        {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": "Hello from the fixture",
                                    },
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                        },
                    )
                    return
                if msgs[-1].get("content") in ("Revise by command", "Try blocked command"):
                    self.respond(
                        200,
                        {
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": "",
                                        "tool_calls": [
                                            {
                                                "id": "command-edit",
                                                "type": "function",
                                                "function": {
                                                    "name": "execute_command",
                                                    "arguments": json.dumps(
                                                        {
                                                            "argv": [
                                                                "fixture-append",
                                                                "sample.txt",
                                                            ],
                                                            "cwd": ".",
                                                        }
                                                    ),
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                        },
                    )
                    return
                if calls == 2 and hold.is_set():
                    reached.set()
                    while hold.is_set():
                        time.sleep(0.05)
                # Use separate calls to verify the real full-file hash and approval.
                msg = {"role": "assistant", "content": "Fixed the fixture"}
                if calls < 2 and msgs[turn].get("content") != "Revise by command":
                    args = {"path": "sample.txt"}
                    name = "read_file"
                    if calls:
                        name = "write_file"
                        args.update(
                            content="fixed", expected_hash=hashlib.sha256(b"original").hexdigest()
                        )
                    msg.update(
                        content="",
                        tool_calls=[
                            {
                                "id": name,
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)},
                            }
                        ],
                    )
                self.respond(
                    200,
                    {
                        "choices": [
                            {
                                "message": msg,
                                "finish_reason": "tool_calls" if "tool_calls" in msg else "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                    },
                )
            elif self.path == "/execs":
                assert data["argv"] == ["fixture-append", "sample.txt"]
                assert files["/files/more.txt"] == b"more"
                files["/files/sample.txt"] += b" again"
                self.respond(201, {"id": "2" * 32})
            elif self.path == "/v1/sandboxes":
                files.clear()
                self.respond(201, {"id": "1" * 32, "status": "ready"})
            elif self.path.endswith("/route"):
                self.respond(200, {"base_url": endpoint, "token": "worker"})
            else:
                self.respond(404)

        def do_PUT(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            files[self.path] = data
            writes.append(data)
            self.respond(204)

        def do_GET(self):
            if self.path.startswith("/execs/"):
                self.respond(200, b'{"seq":1,"kind":"exit","exit_code":0}\n')
                return
            self.respond(200, files[self.path]) if self.path in files else self.respond(404)

        def do_DELETE(self):
            self.respond(204)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    endpoint = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {
        **os.environ,
        "BACKEND_URL": os.environ["OMNI_TEST_BACKEND"],
        "OMNIASSISTANT_BASE_URL": endpoint,
        "OMNIASSISTANT_API_KEY": "fixture",
        "OMNIASSISTANT_AGENT_ENV_URL": endpoint,
        "OMNIASSISTANT_PERMISSION_RULES": "[]",
        "JOURNAL_DIR": str(tmp_path / "private"),
        "APPROVAL_TIMEOUT_SECONDS": "12",
    }
    log = (tmp_path / "worker.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "omniassistant.entrypoints.web_worker"],
        env=env,
        stdout=log,
        stderr=log,
    )
    try:
        with httpx.Client(
            base_url=env["BACKEND_URL"] + "/api/v1", timeout=10, trust_env=False
        ) as c:

            def account():
                auth = {"username": "tester-" + uuid4().hex, "password": "test-fixture-only"}
                c.post("/auth/register", json=auth).raise_for_status()
                return {
                    "Authorization": "Bearer "
                    + c.post("/auth/login", json=auth).json()["data"]["access_token"]
                }

            a, b = account(), account()

            def post(path, body, **kwargs):
                r = c.post(path, json=body, headers=a, **kwargs)
                r.raise_for_status()
                return r.json()["data"]

            w = post("/workspaces", {"name": "suite"})["id"]
            snap = c.post(
                f"/workspaces/{w}/snapshots",
                headers=a,
                data={"paths": '["sample.txt"]'},
                files={"files": ("sample.txt", b"original")},
            )
            snap.raise_for_status()
            sid = post("/sessions", {"workspace_id": w})["id"]
            url = f"/sessions/{sid}/runs"
            payload = {
                "task": "fix sample",
                "snapshot_id": snap.json()["data"]["id"],
                "export_paths": ["sample.txt"],
            }
            h = {**a, "Idempotency-Key": uuid4().hex}
            r = c.post(url, headers=h, json=payload)
            r.raise_for_status()
            rid = r.json()["data"]["run_id"]
            assert c.post(url, headers=h, json=payload).json()["data"]["run_id"] == rid
            assert (
                c.post(url, headers={**a, "Idempotency-Key": uuid4().hex}, json=payload).status_code
                == 409
            )
            path = f"/runs/{rid}"

            def wait_for(predicate):
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    result = c.get(path, headers=a).json()["data"]
                    if predicate(result):
                        return result
                    if result.get("status") in {"interrupted", "failed"}:
                        pytest.fail(str(result))
                    time.sleep(0.2)
                pytest.fail(f"Run did not advance: {result}; worker log {log.name}")

            waiting = wait_for(lambda d: d.get("status") == "waiting_approval")
            approval = path + "/approvals/" + waiting["approvals"][0]["id"]
            assert c.post(approval, headers=b, json={"approved": True}).status_code == 404
            assert post(approval, {"approved": True})["status"] == "approved"
            detail = wait_for(lambda d: d.get("status") == "completed")
            assert detail["input_tokens"] == 300
            artifact = path + "/artifacts/" + detail["artifact_manifest"][0]["id"]
            assert c.get(artifact, headers=a).content == b"fixed"
            assert c.get(artifact, headers=b).status_code == 404
            assert writes.count(b"fixed") == 1
            frames = c.get(path + "/events", headers={**a, "Last-Event-ID": "1"}).text
            events = [
                json.loads(line[5:]) for line in frames.splitlines() if line.startswith("data:")
            ]
            assert events[-1]["type"] == "run.finished"
            assert [e["seq"] for e in events] == list(range(2, events[-1]["seq"] + 1))
            assert "model.requested" not in frames
            assert c.get("/admin/overview", headers=a).status_code == 403
            from redis import Redis

            cache = Redis.from_url(env["REDIS_URL"])
            cache.delete("run:events:" + rid)
            restored = c.get(path + "/events", headers={**a, "Last-Event-ID": "1"})
            restored.raise_for_status()
            assert [
                json.loads(line[5:])
                for line in restored.text.splitlines()
                if line.startswith("data:")
            ] == events
            assert post(approval, {"approved": True})["status"] == "approved"
            assert c.post(approval, headers=a, json={"approved": False}).status_code == 409

            if os.getenv("ADMIN_PASSWORD"):
                admin = c.post(
                    "/auth/login",
                    json={"username": env["ADMIN_USERNAME"], "password": env["ADMIN_PASSWORD"]},
                )
                admin.raise_for_status()
                ah = {"Authorization": "Bearer " + admin.json()["data"]["access_token"]}
                overview = c.get("/admin/overview", headers=ah)
                overview.raise_for_status()
                assert overview.json()["data"]["online_workers"] >= 1
                user = c.get("/auth/me", headers=a).json()["data"]
                quota_url = "/admin/users/" + user["id"]
                c.patch(quota_url, headers=ah, json={"daily_token_limit": 1}).raise_for_status()
                assert (
                    c.post(
                        url, headers={**a, "Idempotency-Key": uuid4().hex}, json=payload
                    ).status_code
                    == 429
                )
                c.patch(quota_url, headers=ah, json={"daily_token_limit": None}).raise_for_status()

            compact = c.post(
                f"/sessions/{sid}/compact",
                headers={**a, "Idempotency-Key": uuid4().hex},
                json={"focus": "tests", "snapshot_id": snap.json()["data"]["id"]},
            )
            compact.raise_for_status()
            path = "/runs/" + compact.json()["data"]["run_id"]
            compressed = wait_for(lambda d: d.get("status") == "completed")
            assert compressed["steps"] == 0
            past_runs = c.get(f"/sessions/{sid}/runs", headers=a).json()["data"]
            original_run = next(item for item in past_runs if item["id"] == rid)
            assert [item["path"] for item in original_run["artifact_manifest"]] == ["sample.txt"]
            history = c.get("/sessions/" + sid, headers=a).json()["data"]
            assert history["session"]["context_snapshot"]["summary"] > 0
            assert any(
                m["kind"] == "user.message" and m["payload"]["text"] == "fix sample"
                for m in history["messages"]
            )

            # A duplicate delivery after completion can only replay the receipt.
            import asyncio

            import aio_pika

            async def redeliver():
                async with await aio_pika.connect(env["AMQP_URL"]) as broker:
                    channel = await broker.channel()
                    await channel.default_exchange.publish(
                        aio_pika.Message(json.dumps({"run_id": rid}).encode()), "agent.run.dispatch"
                    )

            asyncio.run(redeliver())

            def new_run():
                fresh = post("/sessions", {"workspace_id": w})["id"]
                result = c.post(
                    f"/sessions/{fresh}/runs",
                    headers={**a, "Idempotency-Key": uuid4().hex},
                    json=payload,
                )
                result.raise_for_status()
                return "/runs/" + result.json()["data"]["run_id"]

            path = new_run()
            waiting = wait_for(lambda d: d.get("status") == "waiting_approval")
            expired = wait_for(lambda d: d.get("status") == "completed")
            assert expired["approvals"][0]["status"] == "timeout"
            late = path + "/approvals/" + expired["approvals"][0]["id"]
            assert c.post(late, headers=a, json={"approved": True}).status_code == 409
            frames = c.get(path + "/events", headers=a).text
            outcomes = [
                json.loads(line[5:]) for line in frames.splitlines() if line.startswith("data:")
            ]
            assert any(
                event["type"] == "tool.finished"
                and event["data"].get("error_code") == "approval_timeout"
                for event in outcomes
            )
            assert writes.count(b"fixed") == 1

            path = new_run()
            waiting = wait_for(lambda d: d.get("status") == "waiting_approval")
            c.post(path + "/cancel", headers=a).raise_for_status()
            cancelled = wait_for(lambda d: d.get("status") == "cancelled")
            assert cancelled["approvals"][0]["status"] == "cancelled"
            assert writes.count(b"fixed") == 1
            previous_usage = c.get("/usage/summary", headers=a).json()["data"][0]["input_tokens"]

            # A fresh session runs a write, then the worker dies while awaiting the
            # model. Its replacement must settle the old Run without replaying it.
            hold.set()
            second = post("/sessions", {"workspace_id": w})["id"]
            create = c.post(
                f"/sessions/{second}/runs",
                headers={**a, "Idempotency-Key": uuid4().hex},
                json=payload,
            )
            create.raise_for_status()
            second_run = create.json()["data"]["run_id"]
            path = "/runs/" + second_run
            waiting = wait_for(lambda d: d.get("status") == "waiting_approval")
            post(path + "/approvals/" + waiting["approvals"][0]["id"], {"approved": True})
            assert reached.wait(10)
            proc.kill()
            proc.wait(timeout=10)
            hold.clear()
            proc = subprocess.Popen(
                [sys.executable, "-m", "omniassistant.entrypoints.web_worker"],
                env=env,
                stdout=log,
                stderr=log,
            )
            wait_for(lambda d: d.get("status") == "interrupted")
            assert writes.count(b"fixed") == 2
            if os.getenv("OMNI_TEST_BROWSER"):
                subprocess.run(
                    ["node", "tests/workbench.mjs"],
                    cwd="frontend",
                    env=env,
                    check=True,
                    timeout=150,
                )
            assert (
                c.get("/usage/summary", headers=a).json()["data"][0]["input_tokens"]
                == previous_usage
            )

            # A new attachment overrides the current input for this run. A denial
            # or cancellation must not publish that tentative input as the next version.
            def current_version():
                return c.get("/sessions/" + sid, headers=a).json()["data"]["session"][
                    "current_snapshot_id"
                ]

            baseline = current_version()
            for action in ("deny", "cancel"):
                result = c.post(url, headers={**a, "Idempotency-Key": uuid4().hex}, json=payload)
                result.raise_for_status()
                path = "/runs/" + result.json()["data"]["run_id"]
                waiting = wait_for(lambda d: d["status"] == "waiting_approval")
                assert "-original" in waiting["approvals"][0]["preview"]
                if action == "deny":
                    post(path + "/approvals/" + waiting["approvals"][0]["id"], {"approved": False})
                    wait_for(lambda d: d["status"] == "completed")
                else:
                    c.post(path + "/cancel", headers=a).raise_for_status()
                    wait_for(lambda d: d["status"] == "cancelled")
                assert current_version() == baseline

            setting = "/auth/me/auto-approve"
            c.put(setting, headers=a, json={"enabled": True}).raise_for_status()
            assert c.get("/auth/me", headers=b).json()["data"]["auto_approve"] is False
            path = new_run()
            finished = wait_for(lambda d: d["status"] == "completed")
            assert [row["status"] for row in finished["approvals"]] == ["approved"]
            c.put(setting, headers=a, json={"enabled": False}).raise_for_status()
            path = new_run()
            wait_for(lambda d: d["status"] == "waiting_approval")
            c.post(path + "/cancel", headers=a).raise_for_status()
            wait_for(lambda d: d["status"] == "cancelled")

            # Web is execute-only, including direct API calls and stale clients.
            fresh = post("/sessions", {"workspace_id": w})["id"]
            before = c.get(f"/sessions/{fresh}/runs", headers=a).json()["data"]
            for action in ("runs", "compact"):
                for mode in ("plan", "unknown", None, True):
                    rejected = c.post(
                        f"/sessions/{fresh}/{action}",
                        headers={**a, "Idempotency-Key": uuid4().hex},
                        json={"task": "Do not run", "focus": "Do not compact", "mode": mode},
                    )
                    assert rejected.status_code == 400
            assert c.get(f"/sessions/{fresh}/runs", headers=a).json()["data"] == before
            rejected = c.post(
                "/sessions/start",
                headers={**a, "Idempotency-Key": uuid4().hex},
                json={
                    "workspace_id": w,
                    "model_id": "deepseek-flash",
                    "task": "Do not run",
                    "mode": "plan",
                },
            )
            assert rejected.status_code == 400
            assert (
                c.post(
                    f"/sessions/{fresh}/runs",
                    headers={**a, "Idempotency-Key": uuid4().hex},
                    json={
                        "task": "Do not confirm",
                        "confirmed_plan": {"plan_id": "fake", "version": 1},
                    },
                ).status_code
                == 400
            )
            for action in ("confirm", "reject"):
                assert (
                    c.post(
                        f"/sessions/{fresh}/plans/fake/1/{action}",
                        headers={**a, "Idempotency-Key": uuid4().hex},
                    ).status_code
                    == 404
                )
            result = c.post(
                f"/sessions/{fresh}/runs",
                headers={**a, "Idempotency-Key": uuid4().hex},
                json={"task": "Reply hello", "mode": "execute"},
            )
            result.raise_for_status()
            path = "/runs/" + result.json()["data"]["run_id"]
            executed = wait_for(lambda d: d["status"] == "completed")
            assert executed["mode"] == "execute" and executed["confirmed_plan"] is None
            assert executed["configuration"]["values"]["model"] == "deepseek-flash"
            assert "api_key" not in json.dumps(executed["configuration"])

            # The real Web automatic-approval path must never receive a policy-denied call.
            proc.terminate()
            proc.wait(timeout=10)
            env["OMNIASSISTANT_PERMISSION_RULES"] = json.dumps(
                [{"tool": "execute_command", "decision": "deny", "environment": "sandbox"}]
            )
            proc = subprocess.Popen(
                [sys.executable, "-m", "omniassistant.entrypoints.web_worker"],
                env=env,
                stdout=log,
                stderr=log,
            )
            c.put(setting, headers=a, json={"enabled": True}).raise_for_status()
            fresh = post("/sessions", {"workspace_id": w})["id"]
            blocked = c.post(
                f"/sessions/{fresh}/runs",
                headers={**a, "Idempotency-Key": uuid4().hex},
                json={"task": "Try blocked command"},
            )
            blocked.raise_for_status()
            path = "/runs/" + blocked.json()["data"]["run_id"]
            detail = wait_for(lambda d: d["status"] == "completed")
            assert detail["approvals"] == []
            frames = c.get(path + "/events", headers=a).text
            events = [
                json.loads(line[5:]) for line in frames.splitlines() if line.startswith("data:")
            ]
            finished = [e for e in events if e["type"] == "tool.finished"]
            assert len(finished) == 1
            assert finished[0]["data"]["error_code"] == "policy_denied"
            assert finished[0]["data"]["status"] == "denied"
            assert not any(e["type"].startswith("approval.") for e in events)
    finally:
        hold.clear()
        proc.terminate()
        proc.wait(timeout=10)
        server.shutdown()
        server.server_close()
        log.close()


def test_queued_configuration_is_frozen_before_worker_claim():
    """The real Java submit/DB/claim path retains config after catalog edits."""
    from omniassistant.config import Settings
    from omniassistant.configuration import ConfigService

    env = os.environ
    with httpx.Client(
        base_url=env["OMNI_TEST_BACKEND"] + "/api/v1", timeout=10, trust_env=False
    ) as client:
        credentials = {"username": "config-" + uuid4().hex, "password": "test-fixture-only"}
        client.post("/auth/register", json=credentials).raise_for_status()
        login = client.post("/auth/login", json=credentials)
        login.raise_for_status()
        user = {"Authorization": "Bearer " + login.json()["data"]["access_token"]}
        login = client.post(
            "/auth/login",
            json={"username": env["ADMIN_USERNAME"], "password": env["ADMIN_PASSWORD"]},
        )
        login.raise_for_status()
        admin = {"Authorization": "Bearer " + login.json()["data"]["access_token"]}
        models = client.get("/admin/models", headers=admin)
        models.raise_for_status()
        model = next(row for row in models.json()["data"] if row["enabled"])
        endpoint = "/admin/models/" + model["model_id"]
        created = []

        def submit():
            workspace = client.post("/workspaces/default", headers=user)
            workspace.raise_for_status()
            result = client.post(
                "/sessions/start",
                headers={**user, "Idempotency-Key": uuid4().hex},
                json={
                    "workspace_id": workspace.json()["data"]["id"],
                    "model_id": model["model_id"],
                    "task": "Reply hello",
                },
            )
            result.raise_for_status()
            run = result.json()["data"]["run"]["run_id"]
            created.append(run)
            return run

        def claim(run):
            result = client.post(
                env["OMNI_TEST_BACKEND"] + f"/internal/runs/{run}/claim",
                headers={"X-Worker-Token": env["WORKER_TOKEN"]},
                json={"attempt_id": str(uuid4()), "worker_id": "configuration-test"},
            )
            result.raise_for_status()
            assert result.json()["granted"]
            return result.json()["config"]

        try:
            first = submit()
            updated = {**model, "default_limit": model["default_limit"] + 1000}
            client.put(endpoint, headers=admin, json=updated).raise_for_status()
            second = submit()
            for run, limit in ((first, model["default_limit"]), (second, updated["default_limit"])):
                snapshot = claim(run)
                frozen = ConfigService.for_worker(snapshot, Settings(api_key="fixture"))
                assert frozen.values.context_limit == limit
                assert dict(frozen.sources)["context_limit"] == "model_config"
                assert dict(frozen.sources)["model"] == "session"
                assert "input_price_per_m" in snapshot
        finally:
            client.put(endpoint, headers=admin, json=model).raise_for_status()
            for run in created:
                client.post(f"/runs/{run}/cancel", headers=user).raise_for_status()
