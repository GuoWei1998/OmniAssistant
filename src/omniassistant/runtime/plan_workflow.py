"""Plan control at committed tool-batch boundaries, with explicit host review."""

import asyncio
import json
from dataclasses import asdict, replace

from jsonschema import Draft202012Validator, ValidationError

from omniassistant.context.instructions import load_instructions
from omniassistant.contracts.messages import Message, ToolSchema
from omniassistant.contracts.modes import ModeState, tool_available
from omniassistant.contracts.plan_review import PlanReviewDecision, PlanReviewRequest
from omniassistant.errors import EventLogError, ExecutionError
from omniassistant.permissions.protocol import ApprovalRequest
from omniassistant.plans import PlanError, PlanService
from omniassistant.services.workspace.plan_inputs import ConfirmedPlanWorkspace, PlanningWorkspace
from omniassistant.tools.base import parameters
from omniassistant.tools.protocol import ToolResult

ENTER = "EnterPlanMode"
EXIT = "ExitPlanMode"
SCHEMAS = {
    ENTER: ToolSchema(
        ENTER,
        "Enter read-only planning before making changes. Ends this tool batch.",
        parameters({}, []),
    ),
    EXIT: ToolSchema(
        EXIT,
        "Submit a plan for explicit user review. Approval is not automatic. Ends this tool batch.",
        parameters({"plan": {"type": "string", "minLength": 1, "maxLength": 131072}}, ["plan"]),
    ),
}


class PlanWorkflow:
    def __init__(self, engine, session, journal, events, run_id, config, rules, execution, mode):
        self.engine, self.session, self.journal, self.events = engine, session, journal, events
        self.run_id, self.config, self.rules, self.execution = run_id, config, rules, execution
        self.pending = None
        self.plan = None
        self.planner = None
        self.mode = mode
        previous = session.control_state.previous_mode if session.control_state else "execute"
        if session.interrupted:
            old = PlanService.latest(session)
            if old and old.execution_run_id and old.status == "approved":
                PlanService.invalidate(session, journal, old, "execution_interrupted")
                self.mode = "plan"
        self.previous = previous
        self.change(self.mode, emit=False)

    def change(self, mode, phase=None, *, emit=True):
        self.mode = mode
        state = ModeState(
            mode, phase or ("planning" if mode == "plan" else "executing"), self.previous
        )
        self.journal.change_mode(state)
        if emit:
            self.events.emit("mode.changed", asdict(state))
        if mode == "plan" and self.planner is None:
            self.planner = PlanningWorkspace(self.execution.base)
            self.execution.current = self.planner

    def schemas(self, registry):
        ordinary = tuple(
            schema for schema in registry.schemas() if tool_available(self.mode, schema.name)
        )
        return (*ordinary, SCHEMAS[ENTER if self.mode == "execute" else EXIT])

    def is_control(self, name):
        return name in SCHEMAS

    async def prepare(self, call, context, executor):
        """Authorize the request now; transition only after the batch is committed."""
        self.events.emit("tool.called", asdict(call), context.step_id)
        try:
            arguments = json.loads(call.arguments_json)
            Draft202012Validator(SCHEMAS[call.name].parameters).validate(arguments)
            if call.name == EXIT and (
                not arguments["plan"].strip() or len(arguments["plan"].encode()) > 131072
            ):
                raise ValueError("Invalid plan body")
        except (ValueError, ValidationError, RecursionError):
            return ToolResult(
                call.call_id,
                "error",
                {"message": "Invalid plan control arguments."},
                "invalid_arguments",
            )
        if (call.name == ENTER) != (self.mode == "execute"):
            return ToolResult(
                call.call_id,
                "denied",
                {"message": "Control is unavailable in this phase."},
                "plan_wrong_phase",
            )
        verdict = self.engine.permissions.evaluate(
            call.name, context.environment, False, self.rules
        )
        self.events.emit(
            "permission.evaluated",
            {"call_id": call.call_id, "tool": call.name, "stage": "control", **asdict(verdict)},
            context.step_id,
        )
        if verdict.decision == "deny":
            return executor.denied(call)
        if call.name == ENTER and verdict.decision == "ask":
            outcome = await executor.approval.approve(
                ApprovalRequest(
                    call.call_id,
                    call.name,
                    arguments,
                    context.environment,
                    "Enter read-only Plan mode",
                    context.step_id,
                    verdict.revision,
                )
            )
            if not outcome.approved or outcome.expired:
                return executor.approval_failure(
                    call, "timeout" if outcome.expired else outcome.status
                )
        self.pending = (call.name, arguments, verdict.revision)
        return ToolResult(
            call.call_id,
            "ok",
            {
                "message": (
                    "Control request recorded. Host decision follows after batch settlement; "
                    "no execution is authorized yet."
                )
            },
        )

    def instructions(self):
        return load_instructions(self.session.workspace, self.engine.include_global_instructions)

    def permissions(self):
        return self.engine.permissions.snapshot(self.rules)

    def message(self, text):
        message = Message("user", "[Host plan control]\n" + text)
        self.journal.record("messages", messages=[asdict(message)])
        self.session.history.append(message)

    async def propose(self, text):
        evidence = await self.planner.checkpoint(self.config.tool_timeout_s)
        self.plan = PlanService.propose(
            self.session,
            self.journal,
            self.run_id,
            text,
            evidence,
            self.session.instructions or "",
            self.config,
            self.permissions(),
        )
        self.events.emit(
            "plan.proposed",
            {
                "plan_id": self.plan.plan_id,
                "version": self.plan.version,
                "status": self.plan.status,
                "reason": self.plan.reason,
            },
        )
        return self.plan

    async def after_batch(self):
        if self.pending is None:
            return
        name, arguments, revision = self.pending
        self.pending = None
        verdict = self.engine.permissions.evaluate(name, self.execution.label, False, self.rules)
        if verdict.decision == "deny" or verdict.revision != revision:
            self.message(
                "Mode transition denied because its permission changed. Request a new decision."
            )
            return
        if name == ENTER:
            self.previous = self.mode
            PlanService.supersede(self.session, self.journal)
            self.planner = None
            self.session.instructions = self.instructions()
            self.change("plan")
            self.message(
                "Entered Plan mode. Read/search only. Submit the completed plan with ExitPlanMode."
            )
            return
        # Freeze the reviewed version only after every tool result has been committed.
        plan = await self.propose(arguments["plan"])
        self.change("plan", "awaiting_plan_approval")
        self.events.emit(
            "plan.review_requested", {"plan_id": plan.plan_id, "version": plan.version}
        )
        try:
            async with asyncio.timeout(self.engine.plan_review_timeout_s):
                decision = await self.engine.plan_reviewer.review(
                    PlanReviewRequest(plan, self.run_id)
                )
            if type(decision) is not PlanReviewDecision:
                raise PlanError("plan_review_invalid", "Host returned an invalid plan decision.")
        except (asyncio.CancelledError, EventLogError):
            raise
        except TimeoutError:
            raise PlanError(
                "plan_review_timeout", "Plan review expired; no execution was authorized."
            ) from None
        except PlanError:
            raise
        except Exception:
            raise PlanError(
                "plan_review_unavailable",
                "Plan review is unavailable; no execution was authorized.",
            ) from None
        self.events.emit(
            "plan.review_resolved",
            {"plan_id": plan.plan_id, "version": plan.version, "action": decision.action},
        )
        if decision.action == "cancel":
            raise asyncio.CancelledError
        if decision.action == "revise":
            PlanService.save(
                self.session, self.journal, replace(plan, status="rejected", reason="user_rejected")
            )
            self.message(
                "Plan was not approved. Continue planning. User feedback: " + decision.feedback
            )
            self.planner = None
            self.change("plan")
            return
        if plan.status != "pending":
            self.message(
                f"Execution blocked: {plan.reason}. The plan was displayed for discussion only. "
                "Narrow search_code.path to relevant source directories or read named files; "
                "do not repeat a repository-wide search. Submit a new version for review."
            )
            self.planner = None
            self.change("plan")
            return
        # Approval applies to this exact version, not to all future tool calls.
        self.plan = await PlanService.claim(
            self.session,
            self.journal,
            plan.ref,
            self.run_id,
            self.execution.base,
            self.instructions(),
            self.config,
            self.permissions(),
            same_run=True,
        )

        async def before_mutation():
            try:
                await PlanService.check(
                    self.session,
                    self.journal,
                    self.plan,
                    self.execution.base,
                    self.instructions(),
                    self.config,
                    self.permissions(),
                    executing=True,
                )
            except PlanError as error:
                raise ExecutionError(error.code, str(error)) from error

        self.execution.current = ConfirmedPlanWorkspace(self.execution.base, before_mutation)
        self.planner = None
        self.change(self.previous)
        self.message(
            f"User approved plan {plan.plan_id} version {plan.version}. "
            f"Execute this version; tool permissions and approvals still apply.\n{plan.text}"
        )

    async def complete(self, text):
        if self.mode == "plan" and text.strip():
            await self.propose(text)

    def finalize(self, status):
        if self.plan is None:
            return None
        current = self.session.plans[(self.plan.plan_id, self.plan.version)]
        if status != "completed" and current.status in ("pending", "approved"):
            current = PlanService.invalidate(
                self.session, self.journal, current, f"execution_{status}"
            )
        if status != "completed":
            self.planner = None
            self.change("plan")
        return current
