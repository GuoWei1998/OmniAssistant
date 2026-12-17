"""Append-only, flushed run logs and best-effort presentation callbacks."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol


class EventSink(Protocol):
    def append(self, event: dict) -> None: ...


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
