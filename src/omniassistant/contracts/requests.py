"""Inputs accepted by the runtime execution entry points."""

from dataclasses import dataclass

from omniassistant.contracts.runs import RunConfig


@dataclass(frozen=True)
class TaskIntent:
    task: str
    config: RunConfig
    run_id: str | None = None


@dataclass(frozen=True)
class CompactIntent:
    focus: str
    config: RunConfig
    run_id: str | None = None
