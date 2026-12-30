"""One foreground child per Run, with cancellation joined before parent cleanup."""

import asyncio
import json
from dataclasses import asdict, dataclass, replace
from pathlib import PurePosixPath
from uuid import uuid4

from jsonschema import Draft202012Validator, ValidationError

from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.tasks import AgentRequest, TaskRef
from omniassistant.contracts.workspace import ExecutionWorkspace
from omniassistant.errors import EventLogError, ToolError
from omniassistant.events import RunEvents
from omniassistant.hooks import HookRegistry
from omniassistant.permissions.service import PermissionService
from omniassistant.tasks.budget import RunBudget

REPORT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "findings", "limitations"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 4000},
        "findings": {
            "type": "array",
            "maxItems": 20,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "detail"],
                "properties": {
                    "path": {"type": "string", "minLength": 1, "maxLength": 512},
                    "detail": {"type": "string", "minLength": 1, "maxLength": 2000},
                },
            },
        },
        "limitations": {
            "type": "array",
            "maxItems": 10,
            "items": {"type": "string", "maxLength": 1000},
        },
    },
}


@dataclass(frozen=True)
class ChildResources:
    workspace: ExecutionWorkspace
    permissions: PermissionService
    task_rules: tuple[PermissionRule, ...]
    hooks: HookRegistry
    budget: RunBudget
    events: RunEvents
    parent_step: int | None = None


class TaskManager:
    def __init__(self, runner, limits, session, config, resources, directory, snapshot):
        self.runner, self.limits, self.session, self.config = runner, limits, session, config
        self.resources, self.directory, self.snapshot = resources, directory, snapshot
        self.consumed = False
        self.active = None

    async def close(self):
        if self.active is None or self.active.done():
            return
        self.active.cancel()
        # Repeated parent cancellation must not detach its child.
        while not self.active.done():
            try:
                await asyncio.shield(self.active)
            except asyncio.CancelledError:
                continue
        if not self.active.cancelled():
            self.active.result()

    def report(self, result, limit):
        if result.status != "completed":
            return None
        try:
            text = result.final_text
            if len(text.encode()) > limit:
                raise ValueError()
            report = None
            for candidate in self._report_candidates(text):
                try:
                    report = json.loads(candidate)
                    break
                except (ValueError, RecursionError):
                    continue
            if report is None:
                raise ValueError()
            Draft202012Validator(REPORT_SCHEMA).validate(report)
            for item in report["findings"]:
                path = PurePosixPath(item["path"])
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError()
            return report
        except (ValueError, ValidationError, RecursionError):
            return None

    @staticmethod
    def _report_candidates(text):
        # Models often wrap the JSON report in a markdown code fence.
        yield text
        for marker in ("```json", "```"):
            if marker in text:
                start = text.index(marker) + len(marker)
                end = text.find("```", start)
                if end != -1:
                    yield text[start:end]
        if "{" in text and text.rfind("}") > text.index("{"):
            yield text[text.index("{") : text.rfind("}") + 1]

    async def delegate(self, arguments, context):
        if self.consumed:
            raise ToolError("subagent_limit", "Only one analysis delegation is allowed per Run.")
        self.consumed = True
        ref = TaskRef(
            uuid4().hex,
            context.run_id,
            context.run_id,
            context.session_id,
            uuid4().hex,
            uuid4().hex,
            context.call_id,
        )
        resources = replace(self.resources, parent_step=context.step_id)
        config = replace(
            self.config,
            max_steps=min(self.config.max_steps, self.limits.child_steps),
            context_limit=min(self.config.context_limit, self.limits.child_context),
            max_output_tokens=min(self.config.max_output_tokens, self.limits.child_output),
            max_retries=min(self.config.max_retries, 1),
        )
        request = AgentRequest(
            ref,
            arguments["task"],
            tuple(arguments.get("relevant_paths", ())),
            config,
            self.snapshot,
            self.directory,
            self.session.user_id,
            self.session.workspace,
            min(8192, max(256, context.max_result_bytes - 512)),
        )
        data = asdict(ref)
        resources.events.emit("task.created", {**data, "task": request.task}, context.step_id)
        resources.events.emit("task.started", data, context.step_id)
        self.active = asyncio.create_task(self.runner.run(request, resources))
        status, reason, report = "failed", "subagent_error", None
        try:
            done, _ = await asyncio.wait({self.active}, timeout=self.limits.child_timeout_s)
            if not done:
                await self.close()
                reason = "subagent_timeout"
            else:
                result = self.active.result()
                if result.stop_reason == "log_error":
                    raise EventLogError("Could not record the child task.")
                status, reason = result.status, result.stop_reason
                report = self.report(result, request.report_limit)
                if status == "completed" and report is None:
                    status, reason = "failed", "subagent_report_invalid"
        except asyncio.CancelledError:
            status, reason = "cancelled", "parent_cancelled"
            await self.close()
            raise
        except EventLogError:
            reason = "log_error"
            raise
        except Exception:
            # Never expose arbitrary adapter exception text or retain a stale success status.
            status, reason, report = "failed", "subagent_error", None
        finally:
            await self.close()
            log_error = False
            if self.active.done() and not self.active.cancelled():
                try:
                    log_error = self.active.result().stop_reason == "log_error"
                except EventLogError:
                    log_error = True
                except Exception:
                    pass  # The adapter failure has already been converted to a safe result.
            if log_error:
                status, reason = "failed", "log_error"
            resources.events.emit(
                "task.finished",
                {
                    **data,
                    "status": status,
                    "stop_reason": reason,
                },
                context.step_id,
            )
            if log_error:
                raise EventLogError("Could not record the child task.")
        return {
            "task_id": ref.task_id,
            "child_run_id": ref.child_run_id,
            "status": status,
            "stop_reason": reason,
            "report": report,
        }
