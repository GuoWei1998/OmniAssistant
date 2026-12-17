"""Private JSONL trace sink."""

import json
import os
from pathlib import Path

from omniassistant.errors import EventLogError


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
