"""One serial pipeline for validation, approval, execution, and settlement."""

import asyncio
import json
import time
from dataclasses import asdict, replace

from jsonschema import Draft202012Validator, ValidationError

from omniassistant.contracts.messages import ToolCall
from omniassistant.errors import EventLogError, ExecutionError, ToolError
from omniassistant.events import RunEvents
from omniassistant.permissions.protocol import ApprovalHandler, ApprovalRequest
from omniassistant.permissions.service import ApprovalService, PermissionService
from omniassistant.tools.base import ToolRegistry
from omniassistant.tools.protocol import ToolContext, ToolResult


def bound_result(result: ToolResult, max_bytes: int) -> ToolResult:
    """Keep valid JSON and useful metadata while shrinking large text or lists."""
    if max_bytes < 1024:
        raise ValueError("Result budget must be at least 1024 bytes.")
    content = json.loads(json.dumps(result.content, ensure_ascii=False))
    truncated = result.truncated
    while True:
        bounded = replace(result, content=content, truncated=truncated)
        if len(bounded.message().content.encode("utf-8")) <= max_bytes:
            return bounded
        candidates = []

        def visit(value, candidates):
            if isinstance(value, dict):
                for key, item in value.items():
                    if isinstance(item, str) and len(item) > 128:
                        candidates.append((len(item.encode("utf-8")), value, key, item))
                    elif isinstance(item, list) and item:
                        size = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
                        candidates.append((size, value, key, item))
                    elif isinstance(item, dict):
                        visit(item, candidates)

        visit(content, candidates)
        if not candidates:
            content = {"message": "Output exceeded the result size limit."}
        else:
            _, owner, key, value = max(candidates, key=lambda item: item[0])
            owner[key] = value[: len(value) // 2]
        truncated = True


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, approval: ApprovalHandler, events: RunEvents):
        self.registry = registry
        self.policy = PermissionService()
        self.approval = ApprovalService(approval, events)
        self.events = events

    def settle(self, result: ToolResult, context: ToolContext):
        self.events.emit("tool.finished", asdict(result), context.step_id)

    async def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
        self.events.emit("tool.called", asdict(call), context.step_id)
        started = time.monotonic()
        try:
            tool = self.registry.get(call.name)
            if tool is None:
                raise ToolError("unknown_tool", f"Unknown tool: {call.name}")
            try:
                arguments = json.loads(call.arguments_json)
                Draft202012Validator(tool.schema.parameters).validate(arguments)
            except (ValueError, ValidationError, RecursionError) as error:
                raise ToolError(
                    "invalid_arguments", "Arguments do not match the tool schema."
                ) from error
            async with asyncio.timeout(context.timeout_s):
                prepared = await tool.prepare(arguments, context)
            decision = self.policy.evaluate(tool.requires_approval)
            if decision == "deny":
                return ToolResult(
                    call.call_id, "denied", {"message": "Denied by policy."}, "policy_denied"
                )
            if decision == "ask":
                request = ApprovalRequest(
                    call.call_id,
                    call.name,
                    arguments,
                    context.environment if context.execution else str(context.workspace),
                    prepared.preview,
                    context.step_id,
                )
                if not await self.approval.approve(request):
                    return ToolResult(
                        call.call_id, "denied", {"message": "Approval denied."}, "approval_denied"
                    )
                async with asyncio.timeout(context.timeout_s):
                    current = await tool.prepare(arguments, context)
                if current != prepared:
                    raise ToolError("file_conflict", "Operation changed while awaiting approval.")
            await asyncio.sleep(0)
            self.events.emit(
                "tool.started",
                {
                    "call_id": call.call_id,
                    "arguments": arguments,
                    "environment": context.environment,
                },
                context.step_id,
            )
            async with asyncio.timeout(context.timeout_s):
                try:
                    output = await tool.execute(arguments, context)
                except (ToolError, EventLogError, TimeoutError, OSError, UnicodeError):
                    raise
                except Exception as error:
                    raise ToolError("tool_error", f"Tool failed: {type(error).__name__}") from error
            status = "ok"
            code = None
            if call.name == "execute_command" and output.data.get("exit_code") != 0:
                status, code = "error", "command_failed"
            return ToolResult(
                call.call_id,
                status,
                output.data,
                code,
                output.truncated,
                (time.monotonic() - started) * 1000,
            )
        except TimeoutError:
            return ToolResult(
                call.call_id, "timeout", {"message": "Tool deadline exceeded."}, "tool_timeout"
            )
        except ExecutionError:
            raise
        except ToolError as error:
            return ToolResult(call.call_id, "error", {"message": str(error)}, error.code)
        except (OSError, UnicodeError) as error:
            return ToolResult(call.call_id, "error", {"message": str(error)[:1000]}, "io_error")
