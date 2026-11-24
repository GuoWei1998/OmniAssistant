"""Append-only, flushed run logs and best-effort presentation callbacks."""

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from omniassistant.errors import EventLogError


class EventSink(Protocol):
    def append(self, event: dict) -> None: ...


class JsonlEventSink:
    def __init__(self, path: Path):
        self.path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                self._file = os.fdopen(descriptor, "w", encoding="utf-8")
            except BaseException:
                os.close(descriptor)
                raise
        except OSError as error:
            raise EventLogError("Cannot create run log.") from error

    def append(self, event: dict) -> None:
        try:
            self._file.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
            self._file.flush()
        except (OSError, ValueError, TypeError) as error:
            raise EventLogError("Cannot write run log; execution stopped.") from error

    def close(self):
        self._file.close()


class RunEvents:
    def __init__(
        self,
        sink: EventSink,
        session_id: str,
        run_id: str,
        observer: Callable[[dict], None] | None = None,
    ):
        self.sink = sink
        self.session_id = session_id
        self.run_id = run_id
        self.observer = observer
        self.seq = 0

    def emit(self, kind: str, data: dict, step_id: int | None = None):
        event = {
            "schema_version": 1,
            "seq": self.seq + 1,
            "timestamp": datetime.now(UTC).isoformat(),
            "session_id": self.session_id,
            "run_id": self.run_id,
            "step_id": step_id,
            "type": kind,
            "data": data,
        }
        self.sink.append(event)
        self.seq += 1
        if self.observer is not None:
            try:
                self.observer(event)
            except Exception:
                # A broken progress display must neither authorize nor repeat work.
                pass
