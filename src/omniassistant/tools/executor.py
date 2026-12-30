"""One serial pipeline for validation, approval, execution, and settlement."""

import asyncio
import json
import time
from copy import deepcopy
from dataclasses import asdict, replace

from jsonschema import Draft202012Validator, ValidationError

from omniassistant.contracts.hooks import HookContext
from omniassistant.contracts.messages import ToolCall
from omniassistant.contracts.modes import RunMode, tool_available, validate_mode
from omniassistant.contracts.permissions import PermissionRule, validate_rules
from omniassistant.errors import EventLogError, ExecutionError, ToolError
from omniassistant.events import RunEvents
from omniassistant.hooks import HookError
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
    def __init__(
        self,
        registry: ToolRegistry,
        approval: ApprovalHandler,
        events: RunEvents,
        *,
        permissions: PermissionService | None = None,
        task_rules: tuple[PermissionRule, ...] = (),
        approval_timeout_s: float = 300,
        mode: RunMode = "execute",
        hooks=None,
    ):
        validate_mode(mode)
        validate_rules(task_rules)
        self.registry = registry
        self.policy = permissions if permissions is not None else PermissionService()
        self.task_rules = task_rules
        self.mode = mode
        self.approval = ApprovalService(approval, events, timeout_s=approval_timeout_s)
        self.events = events
        self.hooks = hooks
        self._entered = set()

    def hook_context(self, event, call, context, data):
        return HookContext(
            event,
            context.session_id,
            context.run_id,
            self.mode,
            context.environment,
            context.step_id,
            call.call_id,
            {"tool": call.name, **data},
        )

    async def notify_after(self, call, result, context):
        if self.hooks is not None and self.registry.get(call.name) is not None:
            await self.hooks.invoke(
                self.hook_context(
                    "after_tool",
                    call,
                    context,
                    {
                        "result": asdict(result),
                        "entered_execution": call.call_id in self._entered,
                    },
                ),
                tool=call.name,
            )

    def settle(self, result: ToolResult, context: ToolContext):
        self.events.emit("tool.finished", asdict(result), context.step_id)

    def permission(self, call, tool, context, stage):
        verdict = self.policy.evaluate(
            call.name, context.environment, tool.requires_approval, self.task_rules, mode=self.mode
        )
        self.events.emit(
            "permission.evaluated",
            {"call_id": call.call_id, "tool": call.name, "stage": stage, **asdict(verdict)},
            context.step_id,
        )
        return verdict

    @staticmethod
    def denied(call, code="policy_denied"):
        message = (
            "Denied by policy."
            if code == "policy_denied"
            else "Approval is no longer valid; retry for a new decision."
        )
        if code == "plan_read_only":
            message = (
                "Plan mode permits only read_file and search_code. This operation was not executed."
            )
        return ToolResult(call.call_id, "denied", {"message": message}, code)

    @staticmethod
    def approval_failure(call, status):
        messages = {
            "denied": "Approval denied.",
            "timeout": "Approval expired; request a new approval.",
            "unavailable": "Approval service is unavailable; the operation was not executed.",
            "invalid_response": "Approval returned an invalid decision; operation not executed.",
        }
        tool_status = "timeout" if status == "timeout" else "denied"
        if status == "unavailable":
            tool_status = "error"
        return ToolResult(
            call.call_id, tool_status, {"message": messages[status]}, f"approval_{status}"
        )

    async def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
        context = replace(context, call_id=call.call_id)
        self.events.emit("tool.called", asdict(call), context.step_id)
        started = time.monotonic()
        authorization = None
        request = None
        entered_tool = False

        def invalidate(code):
            if authorization is not None and authorization.approved:
                self.events.emit(
                    "approval.invalidated",
                    {"call_id": call.call_id, "approval_id": request.approval_id, "reason": code},
                    context.step_id,
                )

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
            # Deny before preflight: a remote write preview may create/upload a sandbox.
            # Keep the mode floor at the execution boundary, even with an injected policy.
            if not tool_available(self.mode, call.name):
                self.permission(call, tool, context, "before_prepare")
                return self.denied(call, "plan_read_only")
            if self.permission(call, tool, context, "before_prepare").decision == "deny":
                return self.denied(call)
            if self.hooks is not None:
                await self.hooks.invoke(
                    self.hook_context("before_tool", call, context, {"arguments": arguments}),
                    tool=call.name,
                )
                # Hooks may await; do not preflight after permission was revoked.
                if self.permission(call, tool, context, "after_hook").decision == "deny":
                    return self.denied(call)
            async with asyncio.timeout(context.timeout_s):
                prepared = await tool.prepare(arguments, context)
            reviewed = self.permission(call, tool, context, "before_approval")
            if reviewed.decision == "deny":
                return self.denied(call)
            approved_revision = None
            if reviewed.decision == "ask":
                request = ApprovalRequest(
                    call.call_id,
                    call.name,
                    deepcopy(arguments),
                    context.environment,
                    prepared.preview,
                    context.step_id,
                    reviewed.revision,
                )
                authorization = await self.approval.approve(request)
                if not authorization.approved:
                    return self.approval_failure(call, authorization.status)
                approved_revision = reviewed.revision
                after = self.permission(call, tool, context, "after_approval")
                if after.decision == "deny":
                    invalidate("policy_denied")
                    return self.denied(call)
                if after.revision != approved_revision:
                    invalidate("approval_stale")
                    return self.denied(call, "approval_stale")
                async with asyncio.timeout(context.timeout_s):
                    current = await tool.prepare(arguments, context)
                if current != prepared:
                    raise ToolError("file_conflict", "Operation changed while awaiting approval.")
            await asyncio.sleep(0)
            verdict = self.permission(call, tool, context, "before_execute")
            if verdict.decision == "deny":
                invalidate("policy_denied")
                return self.denied(call)
            if (approved_revision is not None and verdict.revision != approved_revision) or (
                verdict.decision == "ask" and approved_revision is None
            ):
                invalidate("approval_stale")
                return self.denied(call, "approval_stale")
            if authorization is not None and authorization.expired:
                invalidate("approval_timeout")
                return self.approval_failure(call, "timeout")
            self.events.emit(
                "tool.started",
                {
                    "call_id": call.call_id,
                    "arguments": deepcopy(arguments),
                    "environment": context.environment,
                },
                context.step_id,
            )
            # Presentation callbacks may revoke policy synchronously during event emission.
            current = self.policy.evaluate(
                call.name,
                context.environment,
                tool.requires_approval,
                self.task_rules,
                mode=self.mode,
            )
            if current.decision == "deny":
                invalidate("policy_denied")
                return self.denied(call)
            if current != verdict:
                invalidate("approval_stale")
                return self.denied(call, "approval_stale")
            if authorization is not None and authorization.expired:
                invalidate("approval_timeout")
                return self.approval_failure(call, "timeout")
            async with asyncio.timeout(tool.execution_timeout(context)):
                try:
                    entered_tool = True
                    self._entered.add(call.call_id)
                    output = await tool.execute(arguments, context)
                except (ToolError, EventLogError, TimeoutError, OSError, UnicodeError):
                    raise
                except Exception as error:
                    raise ToolError("tool_error", f"Tool failed: {type(error).__name__}") from error
            status = "error" if output.error_code else "ok"
            code = output.error_code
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
        except asyncio.CancelledError:
            if not entered_tool:
                invalidate("cancelled")
            raise
        except TimeoutError:
            return ToolResult(
                call.call_id, "timeout", {"message": "Tool deadline exceeded."}, "tool_timeout"
            )
        except ExecutionError:
            raise
        except HookError as error:
            return ToolResult(
                call.call_id,
                "denied" if error.code == "hook_blocked" else "error",
                {"message": str(error)},
                error.code,
            )
        except ToolError as error:
            if error.code == "file_conflict":
                invalidate(error.code)
            return ToolResult(call.call_id, "error", {"message": str(error)}, error.code)
        except (OSError, UnicodeError) as error:
            return ToolResult(call.call_id, "error", {"message": str(error)[:1000]}, "io_error")
