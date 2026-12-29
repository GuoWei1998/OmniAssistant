"""Versioned hook inputs and decisions; no runtime services cross this boundary."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

HookEvent = Literal[
    "before_run", "before_tool", "after_tool", "before_compact", "after_compact", "after_run"
]
HOOK_EVENTS = frozenset(HookEvent.__args__)
BLOCKING_EVENTS = frozenset({"before_run", "before_tool"})


@dataclass(frozen=True)
class HookContext:
    event: HookEvent
    session_id: str
    run_id: str
    mode: str
    environment: str
    step_id: int | None = None
    call_id: str | None = None
    data: dict = field(default_factory=dict)
    hook_id: str = ""
    schema_version: int = 1


@dataclass(frozen=True)
class HookResult:
    action: Literal["continue", "block"] = "continue"
    # A stable reason code, never raw handler output or exception text.
    reason: str = "ok"


HookHandler = Callable[[HookContext, dict], Awaitable[HookResult]]


@dataclass(frozen=True)
class HookHandlerSpec:
    name: str
    version: str
    callback: HookHandler = field(repr=False, compare=False)


@dataclass(frozen=True)
class HookSpec:
    name: str
    event: HookEvent
    handler: str
    tools: tuple[str, ...] = ()
    timeout_s: float = 1
    options_json: str = field(default="{}", repr=False)
