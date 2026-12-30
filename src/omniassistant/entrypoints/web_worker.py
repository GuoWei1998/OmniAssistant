"""Durable RabbitMQ dispatch with a per-Run journal and service-authenticated control."""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import socket
import time
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

import httpx

from omniassistant.application import execute
from omniassistant.bootstrap import build_engine
from omniassistant.config import Settings
from omniassistant.configuration import ConfigService
from omniassistant.contracts.plans import PlanRef
from omniassistant.contracts.requests import CompactIntent, TaskIntent
from omniassistant.errors import ExecutionError
from omniassistant.hooks.builtins import builtin_registry
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.infrastructure.transport.worker_protocol import (
    load_receipt,
    public_event,
    redact,
    run_lock,
    save,
    save_receipt,
    uuid_key,
    verify_snapshot,
)
from omniassistant.integrations.mcp.tools import register_mcp_tools
from omniassistant.permissions.protocol import ApprovalDecision
from omniassistant.permissions.service import PermissionService
from omniassistant.services.api.deepseek import DeepSeekProvider
from omniassistant.services.workspace.agent_env import AgentEnvWorkspace, transfer_paths
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools

LOG = logging.getLogger(__name__)


class Job:
    def __init__(self, worker, run, attempt):
        self.worker, self.run, self.attempt = worker, run, attempt
        self.directory = worker.private / "runs" / run
        self.base = {"run_id": run, "attempt_id": attempt}
        self.offset = self.number = 0
        self.sandbox = None
        self.cancel_requested = False

    async def check(self):
        body = dict(self.base)
        if self.sandbox and self.sandbox.sandbox_id:
            body["sandbox_id"] = self.sandbox.sandbox_id
        reply = await self.worker.api.post(f"/internal/runs/{self.run}/control", json=body)
        reply.raise_for_status()
        self.cancel_requested = reply.json()["cancelled"]
        if not reply.json()["allowed"]:
            raise asyncio.CancelledError

    async def approve(self, request):
        await self.check()
        approval = request.approval_id
        await self.worker.publish(
            "approval",
            {
                **self.base,
                "approval_id": approval,
                "step": request.step,
                "tool": request.tool_name,
                "call_id": request.call_id,
                "preview": redact(request.preview),
                "deadline": int(
                    min(
                        request.expires_at or float("inf"),
                        time.time() + self.worker.approval_timeout,
                    )
                ),
            },
        )
        while True:
            reply = await self.worker.api.get(
                f"/internal/runs/{self.run}/approvals/{approval}", params={"attempt": self.attempt}
            )
            reply.raise_for_status()
            state = reply.json()["status"]
            if state == "cancelled":
                raise asyncio.CancelledError
            if state == "timeout":
                return ApprovalDecision("timeout")
            if state != "pending":
                await self.check()
                return state == "approved"
            await self.worker.wait_control(self.run)

    async def project(self):
        log = self.directory / "events.jsonl"
        if not log.exists():
            return
        with log.open("rb") as stream:
            stream.seek(self.offset)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    return
                event = public_event(json.loads(line))
                if event:
                    await self.worker.publish(
                        "event", {**self.base, **event, "number": self.number + 1}
                    )
                    self.number += 1
                self.offset = stream.tell()

    async def execute(self, claim):
        mode = claim.get("mode", "execute")
        confirmation = claim.get("confirmed_plan")
        if mode != "execute" or confirmation:
            return {
                "status": "failed",
                "stop_reason": "web_plan_disabled",
                "steps": 0,
                "usage": {},
                "final_text": "",
                "error": "Web Plan mode is disabled; start a new conversation.",
                "artifacts": [],
                "removed_paths": [],
                "context_report": None,
                "plan": None,
            }
        resolved = ConfigService.for_worker(claim["config"], self.worker.settings)
        config = resolved.values
        compact = claim["kind"] == "compact"
        sid = uuid_key(claim["session_id"])
        root = (
            self.worker.snapshots / uuid_key(claim["snapshot_id"])
            if claim["snapshot_id"]
            else self.worker.private / "empty" / sid
        )
        if not claim["snapshot_id"]:
            root.mkdir(parents=True, exist_ok=True)
        uploads = verify_snapshot(root, claim["manifest"])
        sessions = self.worker.private / "sessions"
        store = JournalRepository(sessions)
        session = (
            store.load(root, sid) if store.path(sid).exists() else Session(root, session_id=sid)
        )
        session.user_id = claim.get("user_id", "local")
        settings = self.worker.settings
        provider = DeepSeekProvider(
            settings.api_key,
            settings.base_url,
            thinking=config.thinking,
            context_window=config.context_window,
        )
        job = self

        class GuardedWorkspace(AgentEnvWorkspace):
            async def _create(self):
                await job.check()
                record = await super()._create()
                save(job.directory / "sandbox.json", self.sandbox_id)
                await job.check()
                return record

            async def _upload(self, path, content):
                # Check immediately before upload, including write-time revalidation.
                await job.check()
                return await super()._upload(path, content)

            async def command(self, *args, **kwargs):
                await job.check()
                return await super().command(*args, **kwargs)

        def workspace(session, events):
            self.sandbox = GuardedWorkspace(
                settings.agent_env_url,
                root,
                events,
                uploads,
                transfer_paths(claim["exports"]),
                input_hashes={f["path"]: f["sha256"] for f in claim["manifest"]},
                manager_token=settings.agent_env_token,
            )
            return self.sandbox

        try:
            registry = await register_mcp_tools(coding_tools(), settings.mcp_servers)
        except BaseException:
            await provider.aclose()
            raise
        runtime = build_engine(
            provider,
            registry,
            self,
            include_global_instructions=False,
            session_directory=sessions,
            run_directory=self.directory.parent,
            execution_factory=workspace,
            permissions=PermissionService(host_rules=settings.permission_rules),
            approval_timeout_s=self.worker.approval_timeout,
            hooks=builtin_registry(settings.hooks),
            task_limits=settings.task_limits if settings.subagents_enabled else None,
        )
        try:
            await self.check()
            decision = claim.get("plan_decision")
            if decision and not session.interrupted:
                try:
                    ref = PlanRef(decision["plan_id"], decision["version"])
                    current = runtime.get_plan(session, ref)
                    if current.status == "pending" and decision["status"] == "rejected":
                        runtime.reject_plan(session, ref)
                    elif (
                        current.status in ("pending", "approved")
                        and decision["status"] == "invalidated"
                    ):
                        runtime.invalidate_plan(
                            session, ref, decision.get("reason") or "host_invalidated"
                        )
                except ValueError:
                    # Never synthesize missing private evidence from the public projection.
                    pass
            if compact:
                intent = CompactIntent(claim["task"], config, self.run, resolved)
            else:
                intent = TaskIntent(claim["task"], config, self.run, resolved, mode=mode)
            running = asyncio.create_task(execute(runtime, session, intent))
            try:
                while not running.done():
                    await self.project()
                    await self.check()
                    await asyncio.wait([running], timeout=1)
            except asyncio.CancelledError:
                if not self.cancel_requested:
                    raise
            finally:
                if not running.done():
                    running.cancel()
                result = await running
            artifacts = []
            if result.export_path:
                destination = self.worker.artifacts / self.run
                temp = self.worker.artifacts / (self.run + ".partial")
                shutil.copytree(result.export_path, temp)
                for file in sorted(temp.rglob("*")):
                    if not file.is_file():
                        continue
                    name = file.relative_to(temp).as_posix()
                    artifacts.append(
                        {"path": name, "id": hashlib.sha256(name.encode()).hexdigest()}
                    )
                temp.rename(destination)
            projection = None
            if result.plan or confirmation:
                try:
                    reference = result.plan or PlanRef(**confirmation)
                    plan = runtime.get_plan(session, reference)
                    projection = {
                        key: getattr(plan, key)
                        for key in (
                            "plan_id",
                            "version",
                            "text",
                            "status",
                            "reason",
                            "execution_run_id",
                        )
                    }
                except ValueError:
                    pass
            return {
                "status": result.status
                if session.usable and not (self.sandbox and self.sandbox.broken)
                else "interrupted",
                "stop_reason": result.stop_reason,
                "steps": result.steps,
                "usage": asdict(result.usage),
                "usage_report": result.usage_report,
                "final_text": result.final_text,
                "error": result.error,
                "artifacts": artifacts,
                "removed_paths": self.sandbox.removed_paths if self.sandbox else [],
                "context_report": result.context_report,
                "plan": projection,
            }
        finally:
            await provider.aclose()


class Worker:
    def __init__(self, api, channel, redis=None):
        self.api, self.channel = api, channel
        self.redis = redis
        self.approval_timeout = int(os.getenv("APPROVAL_TIMEOUT_SECONDS", "300"))
        if not 1 <= self.approval_timeout <= 3600:
            raise ValueError("Approval timeout must be between 1 and 3600 seconds")
        self.private = Path(os.getenv("JOURNAL_DIR", "/data/private")).resolve()
        self.snapshots = Path(os.getenv("SNAPSHOT_DIR", "/data/snapshots")).resolve()
        self.artifacts = Path(os.getenv("ARTIFACT_DIR", "/data/artifacts")).resolve()
        self.artifacts.mkdir(parents=True, exist_ok=True)
        self.settings = Settings.load()
        if not self.settings.agent_env_url or not self.settings.api_key:
            raise ValueError("Configure the Agent-env URL and DeepSeek credentials")

    async def wait_control(self, run):
        if self.redis is None:
            await asyncio.sleep(0.5)
            return
        from redis.exceptions import RedisError

        try:
            async with self.redis.pubsub() as subscription:
                await subscription.subscribe("run:ctrl:" + run)
                await subscription.get_message(timeout=0.5)
                await subscription.get_message(timeout=1)
        except (RedisError, OSError):
            await asyncio.sleep(0.5)

    async def publish(self, queue, body):
        import aio_pika

        message = aio_pika.Message(
            json.dumps(body).encode(),
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type="text/plain",
            content_encoding="UTF-8",
        )
        await self.channel.default_exchange.publish(message, "agent.run." + queue, mandatory=True)

    async def deliver(self, job, result):
        # Replaying a receipt can republish source numbers. Java deduplicates them.
        await job.project()
        await self.publish("result", {**job.base, **result, "last_number": job.number})

    async def consume(self, message):
        try:
            run = uuid_key(json.loads(message.body)["run_id"])
        except (KeyError, ValueError, TypeError):
            await message.reject(requeue=False)
            return
        async with message.process(requeue=True):
            directory = self.private / "runs" / run
            with run_lock(directory) as acquired:
                if not acquired:
                    return
                receipt = directory / "receipt.json"
                if receipt.exists():
                    saved = load_receipt(receipt)
                    await self.deliver(Job(self, run, saved["attempt_id"]), saved["result"])
                    return
                job = Job(self, run, str(uuid4()))
                response = await self.api.post(
                    f"/internal/runs/{run}/claim",
                    json={**job.base, "worker_id": socket.gethostname()},
                )
                response.raise_for_status()
                claim = response.json()
                if not claim["granted"]:
                    return
                try:
                    result = await job.execute(claim)
                except (Exception, asyncio.CancelledError) as error:
                    LOG.warning("Run %s stopped (%s)", run, type(error).__name__)
                    # Unknown effects are reconciled only after sandbox cleanup.
                    result = {
                        "status": "interrupted",
                        "stop_reason": "worker_error",
                        "artifacts": [],
                    }
                if result.get("status") == "interrupted":
                    await self.cleanup(job)
                save_receipt(receipt, job.attempt, result)
                await self.deliver(job, result)

    async def cleanup(self, job, sandbox=None):
        saved = job.directory / "sandbox.json"
        if saved.exists():
            sandbox = json.loads(saved.read_text())
        if sandbox:
            async with httpx.AsyncClient(trust_env=False) as client:
                res = await client.delete(
                    self.settings.agent_env_url.rstrip("/") + "/v1/sandboxes/" + sandbox,
                    headers={"Authorization": "Bearer " + self.settings.agent_env_token}
                    if self.settings.agent_env_token
                    else {},
                )
                if res.status_code != 404:
                    res.raise_for_status()

    async def reconcile(self):
        while True:
            try:
                await self.api.post("/internal/heartbeat", json={"worker": socket.gethostname()})
                response = await self.api.get("/internal/expired")
                response.raise_for_status()
                for stale in response.json():
                    job = Job(self, uuid_key(stale["id"]), uuid_key(stale["attempt_id"]))
                    with run_lock(job.directory) as acquired:
                        if not acquired:
                            continue
                        receipt = job.directory / "receipt.json"
                        if receipt.exists():
                            result = load_receipt(receipt)["result"]
                        else:
                            await self.cleanup(job, stale.get("sandbox_id"))
                            result = {
                                "status": "interrupted",
                                "stop_reason": "worker_lost",
                                "artifacts": [],
                            }
                            save_receipt(receipt, job.attempt, result)
                        await self.deliver(job, result)
            except (httpx.HTTPError, OSError, ExecutionError):
                LOG.warning("Worker reconciliation unavailable")
            await asyncio.sleep(10)


async def main():
    import aio_pika
    from redis.asyncio import Redis

    connection = await aio_pika.connect_robust(os.environ["AMQP_URL"])
    async with (
        connection,
        Redis.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379"), socket_connect_timeout=1
        ) as redis,
        httpx.AsyncClient(
            base_url=os.environ["BACKEND_URL"],
            headers={"X-Worker-Token": os.environ["WORKER_TOKEN"]},
            trust_env=False,
        ) as api,
    ):
        channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
        await channel.set_qos(prefetch_count=1)
        worker = Worker(api, channel, redis)
        for q in ("dispatch", "approval", "event", "result"):
            queue = await channel.declare_queue(
                "agent.run." + q,
                durable=True,
                arguments={
                    "x-dead-letter-exchange": "",
                    "x-dead-letter-routing-key": "agent.run.dlq",
                },
            )
            if q == "dispatch":
                dispatch = queue
        await channel.declare_queue("agent.run.dlq", durable=True)
        await dispatch.consume(worker.consume)
        await worker.reconcile()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
