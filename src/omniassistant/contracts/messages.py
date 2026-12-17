from dataclasses import dataclass, field
from typing import Literal, Protocol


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
