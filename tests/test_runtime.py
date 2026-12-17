import asyncio
import json
import sys

import pytest
from helpers import Approval, FakeProvider, MemorySink, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.contracts.messages import Usage
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import EventLogError, ModelError
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def run(tmp_path, provider, *, config=None, approval=None, sink_factory=None):
    session = Session(tmp_path)
    options = {"sink_factory": sink_factory} if sink_factory else {}
    runtime = build_engine(provider, coding_tools(), approval or Approval(), **options)
    result = asyncio.run(
        runtime.submit(session, TaskIntent("Fix the bug and run tests.", config or RunConfig()))
    )
    return result, session


def test_read_edit_test_and_report(tmp_path):
    source = tmp_path / "maths.py"
    source.write_text("def add(a, b):\n    return a - b\n")

    def edit(request):
        read_result = json.loads(request.messages[-1].content)
        assert "return a - b" in read_result["content"]["text"]
        return response(
            call(
                "write_file",
                {
                    "path": "maths.py",
                    "content": "def add(a, b):\n    return a + b\n",
                    "expected_hash": read_result["content"]["sha256"],
                },
                "write",
            )
        )

    def report(request):
        result = json.loads(request.messages[-1].content)
        assert result["content"]["exit_code"] == 0
        return response(text="Fixed add; the assertion passed.")

    provider = FakeProvider(
        response(call("read_file", {"path": "maths.py"}, "read")),
        edit,
        response(
            call(
                "execute_command",
                {"argv": [sys.executable, "-c", "from maths import add; assert add(2, 3) == 5"]},
                "test",
            )
        ),
        report,
    )
    approval = Approval()
    result, session = run(tmp_path, provider, approval=approval)
    assert result.status == "completed"
    assert result.steps == 4
    assert "return a + b" in source.read_text()
    assert [request.tool_name for request in approval.requests] == ["write_file", "execute_command"]
    assert len(session.history) == 8
    events = [json.loads(line) for line in open(result.log_path)]
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
    kinds = [event["type"] for event in events]
    assert kinds.index("model.requested") < kinds.index("tool.started")
    assert kinds[-1] == "run.finished"


def test_partial_batch_failure_is_returned_in_order(tmp_path):
    (tmp_path / "file.txt").write_text("hello")

    def finish(request):
        results = [json.loads(message.content) for message in request.messages[-3:]]
        assert [result["call_id"] for result in results] == ["bad", "denied", "good"]
        assert [result["status"] for result in results] == ["error", "denied", "ok"]
        return response(text="Read succeeded; write was denied.")

    provider = FakeProvider(
        response(
            call("unknown", {}, "bad"),
            call("write_file", {"path": "new", "content": "x"}, "denied"),
            call("read_file", {"path": "file.txt"}, "good"),
        ),
        finish,
    )
    result, _ = run(tmp_path, provider, approval=Approval(False))
    assert result.status == "completed"
    assert not (tmp_path / "new").exists()


@pytest.mark.parametrize("finish,reason", [("length", "output_tokens"), ("stop", "protocol")])
def test_invalid_or_truncated_response_does_not_execute(tmp_path, finish, reason):
    provider = FakeProvider(
        response(call("write_file", {"path": "new", "content": "x"}), finish=finish)
    )
    result, _ = run(tmp_path, provider)
    assert result.stop_reason == reason
    assert not (tmp_path / "new").exists()
    assert len(provider.requests) == 1


def test_duplicate_call_ids_are_rejected(tmp_path):
    provider = FakeProvider(
        response(call("read_file", {"path": "x"}), call("read_file", {"path": "y"}))
    )
    result, session = run(tmp_path, provider)
    assert result.stop_reason == "protocol"
    assert len(session.history) == 1


def test_last_step_still_executes_approved_batch(tmp_path):
    provider = FakeProvider(response(call("write_file", {"path": "new", "content": "x"})))
    result, _ = run(tmp_path, provider, config=RunConfig(max_steps=1))
    assert result.status == "limited"
    assert result.stop_reason == "max_steps"
    assert (tmp_path / "new").read_text() == "x"
    assert len(provider.requests) == 1


def test_context_budget_fails_before_network_call(tmp_path):
    provider = FakeProvider(window=100)
    result, _ = run(tmp_path, provider)
    assert result.stop_reason == "context_budget"
    assert provider.requests == []


def test_retry_preserves_request_and_does_not_repeat_tools(tmp_path):
    async def scenario():
        provider = FakeProvider(ModelError("busy", "Busy", retryable=True), response(text="Done"))
        runtime = build_engine(provider, coding_tools(), Approval())
        result = await runtime.submit(Session(tmp_path), TaskIntent("Hello", RunConfig()))
        assert result.status == "completed"
        assert len(provider.requests) == 2
        assert provider.requests[0] is provider.requests[1]

    asyncio.run(scenario())


def test_nonretryable_model_error(tmp_path):
    provider = FakeProvider(ModelError("auth", "Unauthorized"))
    result, _ = run(tmp_path, provider)
    assert result.status == "failed"
    assert result.stop_reason == "auth"
    assert len(provider.requests) == 1


def test_model_deadline(tmp_path):
    class SlowProvider(FakeProvider):
        async def complete(self, request):
            await asyncio.sleep(30)

    result, _ = run(tmp_path, SlowProvider(), config=RunConfig(model_timeout_s=0.01, max_retries=0))
    assert result.stop_reason == "model_timeout"


def test_logging_failure_prevents_tool_side_effect(tmp_path):
    class FailingSink(MemorySink):
        def append(self, event):
            if event["type"] == "tool.started":
                raise EventLogError("Disk is full")
            super().append(event)

    provider = FakeProvider(response(call("write_file", {"path": "new", "content": "x"})))
    result, session = run(tmp_path, provider, sink_factory=lambda path: FailingSink())
    assert result.status == "failed"
    assert result.stop_reason == "log_error"
    assert not session.usable
    assert not (tmp_path / "new").exists()


def test_session_keeps_complete_history_across_runs(tmp_path):
    async def scenario():
        provider = FakeProvider(response(text="First answer"), response(text="Second answer"))
        runtime = build_engine(provider, coding_tools(), Approval())
        session = Session(tmp_path)
        await runtime.submit(session, TaskIntent("First task", RunConfig()))
        await runtime.submit(session, TaskIntent("Second task", RunConfig()))
        assert [message.content for message in provider.requests[1].messages[1:]] == [
            "First task",
            "First answer",
            "Second task",
        ]

    asyncio.run(scenario())


def test_cancel_during_approval_settles_whole_batch(tmp_path):
    async def scenario():
        entered = asyncio.Event()

        class WaitingApproval:
            async def approve(self, request):
                entered.set()
                await asyncio.sleep(30)

        provider = FakeProvider(
            response(
                call("write_file", {"path": "a", "content": "a"}, "a"),
                call("write_file", {"path": "b", "content": "b"}, "b"),
            )
        )
        runtime = build_engine(provider, coding_tools(), WaitingApproval())
        session = Session(tmp_path)
        task = asyncio.create_task(runtime.submit(session, TaskIntent("Write files", RunConfig())))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        result = await task
        assert result.status == "cancelled"
        assert session.usable
        assert [message.tool_call_id for message in session.history[-2:]] == ["a", "b"]
        assert all(
            json.loads(message.content)["status"] == "cancelled" for message in session.history[-2:]
        )
        assert not (tmp_path / "a").exists()
        assert len(provider.requests) == 1

    asyncio.run(scenario())


def test_usage_keeps_unknown_counts_unknown():
    assert Usage().plus(Usage()) == Usage()
    assert Usage(10, 2, 5).plus(Usage(4, 3)) == Usage(14, 5)
    assert Usage(10, 2).plus(Usage()) == Usage()
