"""Public projection and durable receipt handling for one Run."""

import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager
from uuid import UUID

from omniassistant.errors import ExecutionError
from omniassistant.services.workspace.agent_env import TRANSFER_LIMIT, transfer_paths
from omniassistant.services.workspace.paths import read_bytes

SAFE_FIELDS = {
    "step.started": (),
    "step.finished": ("status", "reason"),
    "tool.called": ("name", "call_id"),
    "tool.finished": ("call_id", "status", "error_code", "duration_ms"),
    "context.pruned": ("before", "after"),
    "context.compacted": ("before", "after", "reason"),
    "context.compact_failed": ("before", "after", "reason"),
    "hook.started": ("hook_id", "event", "call_id"),
    "hook.finished": ("hook_id", "event", "call_id", "status", "error_code", "duration_ms"),
    "task.created": ("task_id", "child_run_id", "call_id"),
    "task.started": ("task_id", "child_run_id", "call_id"),
    "task.progress": (
        "task_id",
        "child_run_id",
        "event",
        "child_step",
        "name",
        "status",
        "error_code",
    ),
    "task.finished": ("task_id", "child_run_id", "status", "stop_reason"),
}


def public_event(event):
    kind = event["type"]
    if kind not in SAFE_FIELDS:
        return None
    data = event["data"]
    public = {key: data[key] for key in SAFE_FIELDS[kind] if key in data}
    if kind == "tool.called":
        try:
            args = json.loads(data.get("arguments_json", "{}"))
        except ValueError:
            args = {}
        if isinstance(args, dict):
            public["arguments"] = {
                k: redact(str(v))[:512]
                for k, v in args.items()
                if k in {"path", "cwd", "pattern", "argv"}
            }
    if kind == "tool.finished":
        for key in ("stdout", "stderr"):
            output = data.get("content", {}).get(key)
            if isinstance(output, str) and output:
                public[key] = redact(output)[:2048]
    if kind == "tool.finished" and "exit_code" in data.get("content", {}):
        public["exit_code"] = data["content"]["exit_code"]
    return {"type": kind, "data": {**public, "step": event.get("step_id")}}


def redact(text):
    text = re.sub(
        r"(?i)(bearer\s+|(?:password|api[_-]?key|token)\s*[:=]\s*)[^\s,;]+", r"\1[redacted]", text
    )
    return text[:8192]


def uuid_key(value):
    parsed = str(UUID(value))
    if parsed != value:
        raise ValueError("Noncanonical identifier")
    return value


@contextmanager
def run_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "owner.lock").open("ab") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def save(path, value):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify_snapshot(root, manifest):
    paths = transfer_paths([entry["path"] for entry in manifest])
    if len(paths) != len(manifest):
        raise ValueError("Duplicate snapshot path")
    total = 0
    for name, entry in zip(paths, manifest, strict=True):
        file = root / name
        if file.resolve() != file or entry["size"] > 16 << 20:
            raise ValueError("Invalid snapshot file")
        data = read_bytes(file, min(16 << 20, TRANSFER_LIMIT - total))
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ValueError("Snapshot integrity check failed")
        total += len(data)
    return paths


def load_receipt(path):
    record = json.loads(path.read_text())
    if record.get("schema_version") != 1:
        raise ExecutionError("receipt_version", "Unsupported Worker receipt version.")
    return record


def save_receipt(path, attempt_id, result):
    save(path, {"schema_version": 1, "attempt_id": attempt_id, "result": result})
