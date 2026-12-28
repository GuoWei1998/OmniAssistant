"""Adapt discovered MCP tools to the ordinary validation, policy and approval pipeline."""

import json

from omniassistant.contracts.messages import ToolSchema
from omniassistant.integrations.mcp.client import MCPClient
from omniassistant.tools.base import PreparedOperation, Tool
from omniassistant.tools.protocol import ToolOutput


class MCPTool(Tool):
    def __init__(self, client, definition):
        self.client, self.definition = client, definition
        self.source = {
            "kind": "mcp",
            "server": client.config.name,
            "remote_tool": definition.name,
            "definition_digest": definition.digest,
        }
        self.read_only = definition.name in client.config.read_only
        # Server-supplied annotations cannot grant permissions.
        self.requires_approval = not self.read_only
        self.schema = ToolSchema(
            f"mcp__{client.config.name}__{definition.name}",
            f"External tool from MCP server {client.config.name}. " + definition.description,
            definition.schema,
        )

    async def prepare(self, arguments, context):
        arguments_text = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        preview = arguments_text[:4000] + (" [truncated]" if len(arguments_text) > 4000 else "")
        return PreparedOperation(
            f"MCP server: {self.client.config.name}\nTool: {self.definition.name}\n"
            f"Execution: external service, outside the task sandbox\nArguments: {preview}",
            (self.definition.digest,),
        )

    async def execute(self, arguments, context):
        return ToolOutput(
            await self.client.call(self.definition, arguments, read_only=self.read_only)
        )


async def register_mcp_tools(registry, configurations):
    discovered = []
    for config in configurations:
        client = MCPClient(config)
        discovered.extend(MCPTool(client, definition) for definition in await client.discover())
    # Validate the whole batch before mutating the registry.
    names = [tool.schema.name for tool in discovered]
    if len(set(names)) != len(names) or any(registry.get(name) is not None for name in names):
        raise ValueError("MCP tool name collision.")
    for tool in discovered:
        registry.register(tool)
    return registry
