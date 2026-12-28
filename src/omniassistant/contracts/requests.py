"""Inputs accepted by the runtime execution entry points."""

from dataclasses import dataclass

from omniassistant.contracts.context import validate_skill_ids
from omniassistant.contracts.modes import RunMode, validate_mode
from omniassistant.contracts.permissions import PermissionRule, validate_rules
from omniassistant.contracts.plans import PlanRef
from omniassistant.contracts.runs import ResolvedConfig, RunConfig


@dataclass(frozen=True)
class TaskIntent:
    task: str
    config: RunConfig
    run_id: str | None = None
    configuration: ResolvedConfig | None = None
    permission_rules: tuple[PermissionRule, ...] = ()
    mode: RunMode = "execute"
    skills: tuple[str, ...] = ()

    def __post_init__(self):
        validate_rules(self.permission_rules)
        validate_mode(self.mode)
        validate_skill_ids(self.skills)


@dataclass(frozen=True)
class CompactIntent:
    focus: str
    config: RunConfig
    run_id: str | None = None
    configuration: ResolvedConfig | None = None
    skills: tuple[str, ...] = ()

    def __post_init__(self):
        validate_skill_ids(self.skills)


@dataclass(frozen=True)
class ConfirmPlanIntent:
    plan: PlanRef
    config: RunConfig
    run_id: str | None = None
    configuration: ResolvedConfig | None = None
    permission_rules: tuple[PermissionRule, ...] = ()
    skills: tuple[str, ...] = ()

    def __post_init__(self):
        if not isinstance(self.plan, PlanRef):
            raise ValueError("Expected a specific plan version.")
        validate_rules(self.permission_rules)
        validate_skill_ids(self.skills)
