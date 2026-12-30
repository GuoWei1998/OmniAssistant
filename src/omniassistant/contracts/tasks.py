"""Internal delegation contracts. Model arguments never select capabilities or owners."""

import math
from dataclasses import dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from omniassistant.contracts.context import RunContextSnapshot
from omniassistant.contracts.runs import RunConfig, RunResult

if TYPE_CHECKING:
    from omniassistant.tasks.manager import ChildResources


@dataclass(frozen=True)
class TaskLimits:
    child_steps: int = 8
    child_context: int = 16000
    child_output: int = 2048
    child_timeout_s: float = 120
    max_requests: int = 64
    max_tokens: int = 500000

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if field.name == "child_timeout_s":
                valid = type(value) in (int, float) and math.isfinite(value) and 0 < value <= 600
            else:
                valid = type(value) is int and 0 < value <= 10000000
            if not valid:
                raise ValueError("Invalid Task limits.")
        if self.child_steps > 80 or self.max_requests > 1000:
            raise ValueError("Task step or request limit is too large.")


@dataclass(frozen=True)
class TaskRef:
    task_id: str
    root_run_id: str
    parent_run_id: str
    parent_session_id: str
    child_run_id: str
    child_session_id: str
    call_id: str


@dataclass(frozen=True)
class AgentRequest:
    ref: TaskRef
    task: str
    relevant_paths: tuple[str, ...]
    config: RunConfig
    snapshot: RunContextSnapshot
    directory: Path
    user_id: str
    workspace_path: Path
    report_limit: int


class AgentRunnerPort(Protocol):
    async def run(self, request: AgentRequest, resources: "ChildResources") -> RunResult: ...
