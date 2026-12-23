"""Approved command tool; workspaces own subprocess and remote execution details."""

from omniassistant.contracts.messages import ToolSchema
from omniassistant.errors import ToolError
from omniassistant.tools.base import PreparedOperation, Tool, parameters
from omniassistant.tools.protocol import ToolContext, ToolOutput


class ExecuteCommand(Tool):
    requires_approval = True
    schema = ToolSchema(
        "execute_command",
        "Run an argv list without an implicit shell, after approval. "
        "No interactive input or persistent background jobs. cwd is workspace-relative.",
        parameters(
            {
                "argv": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string"},
                },
                "cwd": {"type": "string"},
            },
            ["argv"],
        ),
    )

    async def prepare(self, arguments: dict, context: ToolContext) -> PreparedOperation:
        if any("\0" in item for item in arguments["argv"]):
            raise ToolError("invalid_arguments", "argv must not contain NUL bytes.")
        if not arguments["argv"][0]:
            raise ToolError("invalid_arguments", "The executable must not be empty.")
        cwd = await context.execution.prepare_command(arguments.get("cwd", "."))
        preview = f"Environment: {context.environment}\ncwd: {cwd!r}\nargv: {arguments['argv']!r}"
        return PreparedOperation(preview, (context.environment, cwd))

    async def execute(self, arguments: dict, context: ToolContext) -> ToolOutput:
        output = await context.execution.command(
            arguments["argv"],
            arguments.get("cwd", "."),
            context.timeout_s,
            context.max_result_bytes // 4,
        )
        return ToolOutput(
            {
                "exit_code": output.exit_code,
                "stdout": output.stdout.decode("utf-8", errors="replace"),
                "stderr": output.stderr.decode("utf-8", errors="replace"),
            },
            truncated=output.truncated,
        )
