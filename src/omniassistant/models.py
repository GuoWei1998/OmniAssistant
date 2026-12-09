"""Provider-neutral values shared by the loop, tools, and CLI."""

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, Protocol
from uuid import uuid4

from omniassistant.execution import ExecutionWorkspace

RunStatus = Literal["completed", "failed", "cancelled", "limited"]
ToolStatus = Literal["ok", "error", "denied", "timeout", "cancelled"]


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments_json: str


@dataclass(frozen=True)
class Message:
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None
    # Only the matching provider interprets these fields (e.g. reasoning_content).
    provider_state: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ToolSchema:
    name: str
    description: str
    parameters: dict


@dataclass(frozen=True)
class ModelRequest:
    model: str
    messages: tuple[Message, ...]
    tools: tuple[ToolSchema, ...]
    max_output_tokens: int


@dataclass(frozen=True)
class Usage:
    input: int | None = None
    output: int | None = None
    cache_hit: int | None = None

    def plus(self, other: "Usage") -> "Usage":
        def add(left, right):
            # A partial sum must not masquerade as the complete run's usage.
            return None if left is None or right is None else left + right

        return Usage(
            add(self.input, other.input),
            add(self.output, other.output),
            add(self.cache_hit, other.cache_hit),
        )


@dataclass(frozen=True)
class ModelCapabilities:
    native_tool_calling: bool
    context_window: int


@dataclass(frozen=True)
class ModelResponse:
    message: Message
    finish_reason: Literal["stop", "tool_calls", "length"]
    usage: Usage = field(default_factory=Usage)


class ModelProvider(Protocol):
    def capabilities(self, model: str) -> ModelCapabilities: ...
    async def complete(self, request: ModelRequest) -> ModelResponse: ...


@dataclass(frozen=True)
class RunConfig:
    model: str = "deepseek-flash"
    max_steps: int = 20
    model_timeout_s: float = 60
    tool_timeout_s: float = 30
    max_output_tokens: int = 8192
    max_retries: int = 2
    max_file_bytes: int = 1024 * 1024
    max_result_bytes: int = 20 * 1024

    context_limit: int = 200_000
    compact_threshold: float = 0.8
    retain_ratio: float = 0.2
    auto_compact: bool = True

    def __post_init__(self):
        if type(self.context_limit) is not int or self.context_limit <= 0:
            raise ValueError("context_limit must be a positive integer.")
        if not 0 < self.retain_ratio < self.compact_threshold < 1:
            raise ValueError("Expected 0 < retain_ratio < compact_threshold < 1.")
        if not self.model.strip():
            raise ValueError("Model must not be empty.")
        for name in ("max_steps", "model_timeout_s", "tool_timeout_s", "max_output_tokens"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive.")
        for name in (
            "max_steps",
            "max_output_tokens",
            "max_retries",
            "max_file_bytes",
            "max_result_bytes",
        ):
            if type(getattr(self, name)) is not int:
                raise ValueError(f"{name} must be an integer.")
        if self.max_retries < 0 or self.max_file_bytes < 1 or self.max_result_bytes < 1024:
            raise ValueError("Invalid retry or output limits (result limit must be >= 1024).")


@dataclass
class Session:
    workspace: Path
    session_id: str = field(default_factory=lambda: uuid4().hex)
    user_id: str = "local"
    history: list[Message] = field(default_factory=list)
    usable: bool = True
    model: str | None = None
    instructions: str | None = None
    last_usage: Usage = field(default_factory=Usage)
    # Input estimate for the last ordinary request, before provider calibration.
    last_estimate: int | None = None
    interrupted: bool = False
    journal_size: int = 0

    def __post_init__(self):
        self.workspace = self.workspace.resolve(strict=True)
        if not self.workspace.is_dir():
            raise ValueError("Workspace must be a directory.")


@dataclass(frozen=True)
class ToolOutput:
    data: dict
    truncated: bool = False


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
    execution: ExecutionWorkspace | None = None

    @property
    def environment(self) -> str:
        return self.execution.label if self.execution else "local"


@dataclass(frozen=True)
class ApprovalRequest:
    call_id: str
    tool_name: str
    arguments: dict
    workspace: str
    preview: str
    step: int = 0


class ApprovalHandler(Protocol):
    async def approve(self, request: ApprovalRequest) -> bool: ...


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: RunStatus
    stop_reason: str
    steps: int
    usage: Usage
    log_path: str
    final_text: str = ""
    error: str | None = None
    export_path: str | None = None
    context_report: dict | None = None
