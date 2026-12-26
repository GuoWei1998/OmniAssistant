"""Run mode is host-controlled and fixed for one submission."""

from dataclasses import dataclass
from typing import Literal

RunMode = Literal["execute", "plan"]
PLAN_TOOLS = frozenset({"read_file", "search_code"})


def validate_mode(mode: RunMode) -> None:
    if mode not in ("execute", "plan"):
        raise ValueError("Run mode must be execute or plan.")


def tool_available(mode: RunMode, name: str) -> bool:
    validate_mode(mode)
    return mode == "execute" or name in PLAN_TOOLS


@dataclass(frozen=True)
class ModeState:
    mode: RunMode
    phase: Literal["executing", "planning", "awaiting_plan_approval"]
    previous_mode: RunMode = "execute"

    def __post_init__(self):
        validate_mode(self.mode)
        validate_mode(self.previous_mode)
        if self.phase not in ("executing", "planning", "awaiting_plan_approval") or (
            (self.mode == "execute") != (self.phase == "executing")
        ):
            raise ValueError("Invalid mode state.")
