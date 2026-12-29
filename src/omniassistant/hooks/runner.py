"""Await checks explicitly; presentation callbacks never authorize work."""

import asyncio
import json
import time
from contextvars import ContextVar
from dataclasses import replace

from omniassistant.contracts.hooks import BLOCKING_EVENTS, HookContext, HookResult
from omniassistant.errors import EventLogError
from omniassistant.hooks.registry import identifier

_ACTIVE = ContextVar("active_hook_runners", default=frozenset())


class HookError(Exception):
    def __init__(self, code, hook_id, reason="failed"):
        self.code, self.hook_id, self.reason = code, hook_id, reason
        super().__init__(f"Hook {hook_id}: {code} ({reason}).")


class HookRunner:
    def __init__(self, registry, events):
        self.registry, self.events = registry, events

    async def invoke(self, context: HookContext, *, tool=None):
        specs = self.registry.match(context.event, tool)
        if not specs:
            return
        if id(self) in _ACTIVE.get():
            raise HookError("hook_reentry", specs[0].name)
        token = _ACTIVE.set(_ACTIVE.get() | {id(self)})
        deadline = time.monotonic() + self.registry.trigger_timeout_s
        try:
            for spec in specs:
                started = time.monotonic()
                data = {"hook_id": spec.name, "event": context.event, "call_id": context.call_id}
                self.events.emit("hook.started", data, context.step_id)
                status, code, reason = "ok", None, "ok"
                cancelled = None
                try:
                    # Each handler gets independent JSON values, never shared runtime objects.
                    snapshot = replace(
                        context, hook_id=spec.name, data=json.loads(json.dumps(context.data))
                    )
                    remaining = max(0, deadline - time.monotonic())
                    if remaining <= 0:
                        raise TimeoutError()
                    async with asyncio.timeout(min(spec.timeout_s, remaining)):
                        result = await self.registry.handler(spec.handler)(
                            snapshot, json.loads(spec.options_json)
                        )
                    if (
                        type(result) is not HookResult
                        or result.action not in {"continue", "block"}
                        or not identifier(result.reason)
                        or len(result.reason.encode()) > 64
                        or (result.action == "block" and context.event not in BLOCKING_EVENTS)
                    ):
                        status, code, reason = "error", "hook_invalid_result", "invalid_result"
                    elif result.action == "block":
                        status, code, reason = "blocked", "hook_blocked", result.reason
                except asyncio.CancelledError as error:
                    status, code, reason = "cancelled", "hook_cancelled", "cancelled"
                    cancelled = error
                except EventLogError:
                    raise
                except TimeoutError:
                    status, code, reason = "timeout", "hook_timeout", "timeout"
                except Exception:
                    status, code, reason = "error", "hook_error", "handler_failed"
                self.events.emit(
                    "hook.finished",
                    {
                        **data,
                        "status": status,
                        "error_code": code,
                        "reason": reason,
                        "duration_ms": (time.monotonic() - started) * 1000,
                    },
                    context.step_id,
                )
                if cancelled is not None:
                    raise cancelled
                if code and context.event in BLOCKING_EVENTS:
                    raise HookError(code, spec.name, reason)
        finally:
            _ACTIVE.reset(token)
