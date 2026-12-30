"""Tool registration and explicit preflight checks, independent of model APIs."""

from abc import ABC, abstractmethod
from dataclasses import dataclass

from jsonschema import Draft202012Validator

from omniassistant.contracts.messages import ToolSchema
from omniassistant.tools.protocol import ToolContext, ToolOutput


@dataclass(frozen=True)
class PreparedOperation:
    preview: str = ""
    fingerprint: tuple = ()


class Tool(ABC):
    schema: ToolSchema
    requires_approval = False
    source: dict | None = None

    def execution_timeout(self, context: ToolContext) -> float | None:
        return context.timeout_s

    async def prepare(self, arguments: dict, context: ToolContext) -> PreparedOperation:
        return PreparedOperation()

    @abstractmethod
    async def execute(self, arguments: dict, context: ToolContext) -> ToolOutput: ...


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self._frozen = False

    def register(self, tool: Tool):
        if self._frozen:
            raise ValueError("Tool registry is frozen for this runtime.")
        if tool.schema.name in self._tools:
            raise ValueError(f"Duplicate tool: {tool.schema.name}")
        Draft202012Validator.check_schema(tool.schema.parameters)
        self._tools[tool.schema.name] = tool

    def freeze(self):
        self._frozen = True

    def schemas(self) -> tuple[ToolSchema, ...]:
        return tuple(tool.schema for tool in self._tools.values())

    def sources(self) -> list[dict]:
        return [{"name": name, **tool.source} for name, tool in self._tools.items() if tool.source]

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)


def parameters(properties: dict, required: list[str]) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
