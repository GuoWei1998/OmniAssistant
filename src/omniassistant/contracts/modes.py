"""Run mode is host-controlled and fixed for one submission."""

from typing import Literal

RunMode = Literal["execute", "plan"]
PLAN_TOOLS = frozenset({"read_file", "search_code"})


def validate_mode(mode: RunMode) -> None:
    if mode not in ("execute", "plan"):
        raise ValueError("Run mode must be execute or plan.")


def tool_available(mode: RunMode, name: str) -> bool:
    validate_mode(mode)
    return mode == "execute" or name in PLAN_TOOLS
