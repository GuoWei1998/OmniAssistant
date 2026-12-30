import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from omniassistant.contracts.messages import Message
from omniassistant.contracts.workspace import ExecutionWorkspace

if TYPE_CHECKING:
    from omniassistant.tasks.manager import TaskManager

ToolStatus = Literal["ok", "error", "denied", "timeout", "cancelled"]


@dataclass(frozen=True)
class ToolOutput:
    data: dict
    truncated: bool = False
    error_code: str | None = None


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    status: ToolStatus
    content: dict
    error_code: str | None = None
    truncated: bool = False
    duration_ms: float = 0

    def message(self) -> Message:
        return Message(
            "tool", json.dumps(asdict(self), ensure_ascii=False), tool_call_id=self.call_id
        )


@dataclass(frozen=True)
class ToolContext:
    workspace: Path
    session_id: str
    run_id: str
    step_id: int
    timeout_s: float
    max_file_bytes: int = 1024 * 1024
    max_result_bytes: int = 20 * 1024
    execution: ExecutionWorkspace = field(kw_only=True)
    tasks: "TaskManager | None" = field(default=None, kw_only=True)
    call_id: str | None = field(default=None, kw_only=True)

    @property
    def environment(self) -> str:
        return self.execution.label
