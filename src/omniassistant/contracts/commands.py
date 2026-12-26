"""Host-independent command inputs, results and public errors."""

from dataclasses import dataclass, field
from typing import Literal

from omniassistant.contracts.plans import PlanRef

CommandHost = Literal["cli", "web", "evaluation"]
CommandKind = Literal["query", "control", "host", "execution"]
CommandErrorCode = Literal[
    "unknown_command", "invalid_arguments", "unsupported_host", "unavailable_state"
]


@dataclass(frozen=True)
class CommandArguments:
    selector: str | None = None
    plan_id: str | None = None
    version: int | None = None
    text: str = ""

    def __post_init__(self):
        if (self.plan_id is None) != (self.version is None):
            raise ValueError("Plan ID and version must be provided together.")
        if self.plan_id is not None:
            PlanRef(self.plan_id, self.version)
        if not isinstance(self.text, str) or (
            self.selector is not None
            and (not isinstance(self.selector, str) or not self.selector.strip())
        ):
            raise ValueError("Invalid command arguments.")

    @property
    def plan(self) -> PlanRef | None:
        if self.plan_id is None:
            return None
        return PlanRef(self.plan_id, self.version)


@dataclass(frozen=True)
class CommandRequest:
    name: str
    arguments: CommandArguments


@dataclass(frozen=True)
class CommandData:
    command: str
    data: dict
    message: str | None = None
    mode_changed: bool = False
    kind: Literal["data"] = field(default="data", init=False)


@dataclass(frozen=True)
class HostActionResult:
    command: str
    action: Literal["new", "resume", "exit"]
    selector: str | None = None
    kind: Literal["host_action"] = field(default="host_action", init=False)


@dataclass(frozen=True)
class CommandFailure:
    command: str
    code: CommandErrorCode
    message: str
    usage: str | None = None
    reason: str | None = None
    kind: Literal["error"] = field(default="error", init=False)


CommandResult = CommandData | HostActionResult | CommandFailure


class CommandError(ValueError):
    """Typed public failure; ValueError compatibility keeps existing hosts working."""

    def __init__(
        self,
        code: CommandErrorCode,
        command: str,
        message: str,
        usage: str | None = None,
        *,
        reason: str | None = None,
    ):
        super().__init__(message)
        self.result = CommandFailure(command, code, message, usage, reason)

    @property
    def code(self) -> CommandErrorCode:
        return self.result.code
