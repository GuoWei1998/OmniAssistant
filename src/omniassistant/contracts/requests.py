"""Inputs accepted by the runtime execution entry points."""

from dataclasses import dataclass

from omniassistant.contracts.permissions import PermissionRule, validate_rules
from omniassistant.contracts.runs import ResolvedConfig, RunConfig


@dataclass(frozen=True)
class TaskIntent:
    task: str
    config: RunConfig
    run_id: str | None = None
    configuration: ResolvedConfig | None = None
    permission_rules: tuple[PermissionRule, ...] = ()

    def __post_init__(self):
        validate_rules(self.permission_rules)


@dataclass(frozen=True)
class CompactIntent:
    focus: str
    config: RunConfig
    run_id: str | None = None
    configuration: ResolvedConfig | None = None
