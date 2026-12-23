import asyncio
import os
import sys

import pytest
from helpers import Approval, FakeProvider, MemorySink, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.contracts.messages import ToolSchema
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import EventLogError, ModelError
from omniassistant.events import RunEvents
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools
from omniassistant.tools.base import Tool, parameters
from omniassistant.tools.executor import ToolExecutor
from omniassistant.tools.protocol import ToolContext
from omniassistant.tools.scheduler import ToolScheduler


def test_ordinary_tool_exception_does_not_abort_batch(tmp_path):
    class BrokenTool(Tool):
        schema = ToolSchema("broken", "Broken tool", parameters({}, []))

        async def execute(self, arguments, context):
            raise RuntimeError("Unexpected tool failure")

    async def scenario():
        registry = coding_tools()
        registry.register(BrokenTool())
        sink = MemorySink()
        executor = ToolScheduler(ToolExecutor(registry, Approval(), RunEvents(sink, "s", "r")))
        results = await executor.execute_batch(
            (call("broken", {}, "bad"), call("search_code", {"pattern": "anything"}, "good")),
            ToolContext(tmp_path, "s", "r", 1, 1, execution=LocalWorkspace(tmp_path)),
        )
        assert results[0].error_code == "tool_error"
        assert results[1].status == "ok"

    asyncio.run(scenario())


def test_cancel_while_process_is_being_created(tmp_path, monkeypatch):
    async def scenario():
        spawned = asyncio.Event()
        release = asyncio.Event()
        original = asyncio.create_subprocess_exec
        processes = []

        async def delayed_spawn(*args, **kwargs):
            process = await original(*args, **kwargs)
            processes.append(process)
            spawned.set()
            await release.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_spawn)
        executor = ToolScheduler(
            ToolExecutor(coding_tools(), Approval(), RunEvents(MemorySink(), "s", "r"))
        )
        task = asyncio.create_task(
            executor.execute_batch(
                (
                    call(
                        "execute_command",
                        {
                            "argv": [
                                sys.executable,
                                "-c",
                                "import time; print('x'*200000); time.sleep(30)",
                            ]
                        },
                    ),
                ),
                ToolContext(tmp_path, "s", "r", 1, 30, execution=LocalWorkspace(tmp_path)),
            )
        )
        await asyncio.wait_for(spawned.wait(), 2)
        task.cancel()
        release.set()
        results = await asyncio.wait_for(task, 3)
        assert results[0].status == "cancelled"
        with pytest.raises(ProcessLookupError):
            os.kill(processes[0].pid, 0)

    asyncio.run(scenario())


def test_failed_result_logging_blocks_session_and_never_repeats_write(tmp_path):
    class BrokenResultSink(MemorySink):
        def append(self, event):
            if event["type"] == "tool.finished":
                raise EventLogError("No space for result")
            super().append(event)

    async def scenario():
        provider = FakeProvider(response(call("write_file", {"path": "new", "content": "done"})))
        runtime = build_engine(
            provider, coding_tools(), Approval(), sink_factory=lambda path: BrokenResultSink()
        )
        session = Session(tmp_path)
        result = await runtime.submit(session, TaskIntent("Write", RunConfig()))
        assert result.status == "failed"
        assert not session.usable
        assert (tmp_path / "new").read_text() == "done"
        with pytest.raises(ValueError, match="unknown"):
            await runtime.submit(session, TaskIntent("Retry", RunConfig()))
        assert len(provider.requests) == 1

    asyncio.run(scenario())


def test_healthy_retry_after_completed_tool_never_replays_tool(tmp_path):
    async def scenario():
        approval = Approval()
        provider = FakeProvider(
            response(call("write_file", {"path": "new", "content": "done"})),
            ModelError("busy", "Busy", retryable=True),
            response(text="Done"),
        )
        runtime = build_engine(provider, coding_tools(), approval)
        result = await runtime.submit(Session(tmp_path), TaskIntent("Write", RunConfig()))
        assert result.status == "completed"
        assert len(approval.requests) == 1
        assert provider.requests[1] is provider.requests[2]

    asyncio.run(scenario())
