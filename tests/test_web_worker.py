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
