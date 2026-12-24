"""Approval expiry and callback failures never authorize a tool side effect."""

import asyncio
from types import SimpleNamespace

import pytest
from helpers import Approval, MemorySink, call
from test_permissions import Probe

from omniassistant.errors import EventLogError
from omniassistant.events import RunEvents
from omniassistant.permissions import service as approval_module
from omniassistant.permissions.protocol import ApprovalDecision, ApprovalRequest
from omniassistant.permissions.service import ApprovalService
from omniassistant.services.workspace.local import LocalWorkspace
from omniassistant.tools.base import ToolRegistry
from omniassistant.tools.executor import ToolExecutor
from omniassistant.tools.protocol import ToolContext
from omniassistant.tools.scheduler import ToolScheduler


def execute(tmp_path, handler, *, timeout=1, tool=None):
    tool = tool or Probe()
    sink = MemorySink()
    registry = ToolRegistry()
    registry.register(tool)
    executor = ToolScheduler(
        ToolExecutor(
            registry,
            handler,
            RunEvents(sink, "s", "r"),
            approval_timeout_s=timeout,
        )
    )
    context = ToolContext(tmp_path, "s", "r", 1, 1, execution=LocalWorkspace(tmp_path))
    result = asyncio.run(executor.execute_batch((call("probe", {}),), context))[0]
    return result, tool, sink.events


@pytest.mark.parametrize(
    "error,code,status",
    [
        (TimeoutError("secret-token"), "approval_timeout", "timeout"),
        (ConnectionError("secret-token"), "approval_unavailable", "error"),
        (RuntimeError("secret-token"), "approval_unavailable", "error"),
    ],
)
def test_callback_errors_have_approval_specific_codes_without_leaking_details(
    tmp_path, error, code, status
):
    class Broken:
        async def approve(self, request):
            raise error

    result, tool, events = execute(tmp_path, Broken())
    assert result.error_code == code and result.status == status
    assert not tool.executed
    assert "secret-token" not in str(result) and "secret-token" not in str(events)
    resolved = next(e["data"] for e in events if e["type"] == "approval.resolved")
    assert resolved["approved"] is False
    assert resolved["status"] in ("timeout", "unavailable")


def test_waiting_for_approval_has_its_own_timeout(tmp_path):
    cancelled = []

    class Waiting:
        async def approve(self, request):
            assert request.expires_at is not None
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)

    result, tool, events = execute(tmp_path, Waiting(), timeout=0.01)
    assert result.error_code == "approval_timeout" and result.status == "timeout"
    assert not tool.executed and cancelled == [True]
    assert [e["data"]["status"] for e in events if e["type"] == "approval.resolved"] == ["timeout"]


@pytest.mark.parametrize(
    "value,code",
    [
        (None, "approval_invalid_response"),
        ("approved", "approval_invalid_response"),
        ({"approved": True}, "approval_invalid_response"),
        (ApprovalDecision("denied"), "approval_denied"),
        (ApprovalDecision("timeout"), "approval_timeout"),
    ],
)
def test_invalid_or_negative_host_decisions_never_execute(tmp_path, value, code):
    result, tool, _ = execute(tmp_path, Approval(value))
    assert result.error_code == code and not tool.executed


def fake_clock(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(
        approval_module,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            time=lambda: 1000 + clock[0],
        ),
    )
    return clock


def test_late_synchronous_approval_is_rejected_even_without_a_cancellation_yield(
    tmp_path, monkeypatch
):
    clock = fake_clock(monkeypatch)
    handler = Approval(on_request=lambda _: clock.__setitem__(0, 100.0))
    result, tool, events = execute(tmp_path, handler, timeout=5)
    assert result.error_code == "approval_timeout" and not tool.executed
    assert (
        next(e["data"] for e in events if e["type"] == "approval.resolved")["status"] == "timeout"
    )


def test_approval_expiring_during_preflight_is_invalidated_before_execution(tmp_path, monkeypatch):
    clock = fake_clock(monkeypatch)

    async def recheck(count):
        if count == 2:
            clock[0] += 10

    result, tool, events = execute(tmp_path, Approval(), timeout=5, tool=Probe(on_prepare=recheck))
    assert tool.prepared == 2 and not tool.executed
    assert result.error_code == "approval_timeout"
    approved = next(e["data"] for e in events if e["type"] == "approval.resolved")
    invalidated = next(e["data"] for e in events if e["type"] == "approval.invalidated")
    assert approved["approved"] is True
    assert invalidated["approval_id"] == approved["approval_id"]
    assert invalidated["reason"] == "approval_timeout"
    assert not any(e["type"] == "tool.started" for e in events)


def test_each_operation_requires_a_fresh_approval_id():
    async def scenario():
        sink = MemorySink()
        handler = Approval()
        service = ApprovalService(handler, RunEvents(sink, "s", "r"))
        for _ in range(2):
            await service.approve(ApprovalRequest("same-call", "probe", {}, "local", "preview"))
        assert len({request.approval_id for request in handler.requests}) == 2
        assert all(request.expires_at is not None for request in handler.requests)

    asyncio.run(scenario())


def test_audit_failure_is_not_hidden_as_an_approval_transport_error(tmp_path):
    class BrokenAudit:
        async def approve(self, request):
            raise EventLogError("cannot save")

    with pytest.raises(EventLogError):
        execute(tmp_path, BrokenAudit())


@pytest.mark.parametrize("timeout", [0, -1, True, float("inf"), float("nan")])
def test_invalid_approval_timeout_is_rejected(timeout):
    with pytest.raises(ValueError):
        ApprovalService(Approval(), RunEvents(MemorySink(), "s", "r"), timeout_s=timeout)


def test_cancel_after_approval_invalidates_grant_and_never_enters_tool(tmp_path):
    async def scenario():
        waiting = asyncio.Event()

        async def preflight(count):
            if count == 2:
                waiting.set()
                await asyncio.Event().wait()

        tool = Probe(on_prepare=preflight)
        registry = ToolRegistry()
        registry.register(tool)
        sink = MemorySink()
        scheduler = ToolScheduler(ToolExecutor(registry, Approval(), RunEvents(sink, "s", "r")))
        context = ToolContext(tmp_path, "s", "r", 1, 1, execution=LocalWorkspace(tmp_path))
        task = asyncio.create_task(scheduler.execute_batch((call("probe", {}),), context))
        await waiting.wait()
        task.cancel()
        assert (await task)[0].status == "cancelled"
        assert not tool.executed
        invalidated = [e for e in sink.events if e["type"] == "approval.invalidated"]
        assert len(invalidated) == 1 and invalidated[0]["data"]["reason"] == "cancelled"

    asyncio.run(scenario())
