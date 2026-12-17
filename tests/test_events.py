import json
import os
import stat

import pytest

from omniassistant.errors import EventLogError
from omniassistant.infrastructure.trace.jsonl import JsonlEventSink


def test_log_is_private_even_with_permissive_umask(tmp_path):
    path = tmp_path / "run/events.jsonl"
    previous = os.umask(0)
    try:
        sink = JsonlEventSink(path)
    finally:
        os.umask(previous)
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        sink.append({"type": "run.started", "data": {"task": "测试"}})
        # The flushed event is readable before the writer closes.
        assert json.loads(path.read_text())["data"]["task"] == "测试"
    finally:
        sink.close()


def test_existing_log_is_never_overwritten(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text("original")
    with pytest.raises(EventLogError):
        JsonlEventSink(path)
    assert path.read_text() == "original"
