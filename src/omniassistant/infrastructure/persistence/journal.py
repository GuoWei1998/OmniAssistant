"""Append-only session journal. Each line commits one complete transition."""

import fcntl
import json
import os
import re
from pathlib import Path

from omniassistant.contracts.context import RunContextSnapshot
from omniassistant.contracts.messages import Message, ToolCall, Usage
from omniassistant.contracts.modes import ModeState
from omniassistant.contracts.plans import decode_plan
from omniassistant.errors import EventLogError
from omniassistant.sessions.transcript import Session


def decode_message(raw: dict) -> Message:
    return Message(**{**raw, "tool_calls": tuple(ToolCall(**c) for c in raw["tool_calls"])})


class JournalRepository:
    def __init__(self, directory: Path):
        self.directory = directory

    def path(self, session_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
            raise ValueError("Invalid session ID.")
        return self.directory / (session_id + ".jsonl")

    def acquire(self, session: Session):
        """Hold a single-writer lock for the run and reject stale in-memory views."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path(session.session_id), os.O_RDWR | os.O_CREAT, 0o600)
            stream = os.fdopen(fd, "rb+")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if os.fstat(fd).st_size != session.journal_size:
                    raise EventLogError("Session has advanced. Resume it again before continuing.")
                return stream
            except BaseException:
                stream.close()
                raise
        except BlockingIOError as error:
            raise EventLogError("This session is active in another process.") from error
        except OSError as error:
            raise EventLogError("Cannot open session journal.") from error

    def append(self, session_id: str, kind: str, **fields):
        record = (
            json.dumps(dict(schema_version=1, type=kind, **fields), ensure_ascii=False).encode()
            + b"\n"
        )
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path(session_id), os.O_APPEND | os.O_WRONLY | os.O_CREAT, 0o600)
            with os.fdopen(fd, "ab") as stream:
                stream.write(record)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as error:
            raise EventLogError("Cannot commit session journal.") from error

    def load(self, workspace: Path, selector: str) -> Session:
        if selector == "last":
            paths = self.directory.glob("*.jsonl")
            path = max(paths, key=lambda p: p.stat().st_mtime_ns, default=None)
            if path is None:
                raise ValueError("No saved sessions in this workspace.")
        else:
            path = self.path(selector)
        session = Session(workspace, session_id=path.stem)
        # A crash can leave a partial final transaction. Only newline-terminated
        # records committed; remove the fragment so the next append starts cleanly.
        with path.open("rb+") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError("This session is active in another process.") from error
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    stream.truncate(stream.tell() - len(line))
                    session.interrupted = True
                    break
                try:
                    record = json.loads(line)
                    if record.get("schema_version") != 1:
                        raise ValueError("Unsupported journal version. Run the offline migration.")
                    self.apply(session, record)
                except (KeyError, IndexError, TypeError, ValueError) as error:
                    raise ValueError(f"Invalid session journal {path.name}: {error}") from error
            session.journal_size = os.fstat(stream.fileno()).st_size
        return session

    @staticmethod
    def apply(session, record):
        kind = record["type"]
        if kind == "started":
            raw = record.get("context_snapshot")
            session.context_snapshot = RunContextSnapshot.decode(raw) if raw is not None else None
            session.last_mode = record.get("mode", "execute")
            session.run_sequence += 1
            session.model = record["model"]
            session.interrupted = True
        if kind in {"started", "messages"}:
            session.history.extend(decode_message(raw) for raw in record["messages"])
        elif kind == "prune":
            for index, raw in record["replacements"].items():
                session.history[int(index)] = decode_message(raw)
        elif kind == "compact":
            session.history[: record["count"]] = [decode_message(record["summary"])]
        elif kind == "finished":
            session.interrupted = False
            session.last_usage = Usage(**record["last_usage"])
        elif kind == "mode_changed":
            session.control_state = ModeState(**record["state"])
        elif kind == "plan":
            plan = decode_plan(record["plan"])
            session.plans[(plan.plan_id, plan.version)] = plan
        else:
            raise ValueError("Unknown journal record.")
