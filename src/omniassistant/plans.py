"""Plan lifecycle under the session write lease; approvals never come from the model."""

import asyncio
import hashlib
import json
from dataclasses import asdict, replace
from uuid import uuid4

from omniassistant.contracts.plans import PlanRef, PlanVersion


class PlanError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


class PlanService:
    @staticmethod
    def save(session, journal, plan):
        journal.record("plan", plan=asdict(plan))
        session.plans[(plan.plan_id, plan.version)] = plan
        return plan

    @staticmethod
    def latest(session):
        return next(reversed(session.plans.values()), None)

    @classmethod
    def select(cls, session, ref: PlanRef):
        plan = session.plans.get((ref.plan_id, ref.version))
        if plan is None or plan.owner_id != session.user_id:
            raise PlanError("plan_not_found", "Plan version was not found in this session.")
        if plan != cls.latest(session):
            raise PlanError("plan_stale", "A newer plan version exists. Review that version.")
        return plan

    @classmethod
    def invalidate(cls, session, journal, plan, reason):
        return cls.save(session, journal, replace(plan, status="invalidated", reason=reason))

    @classmethod
    def supersede(cls, session, journal):
        plan = cls.latest(session)
        if plan and plan.execution_run_id is None and plan.status in ("pending", "approved"):
            cls.invalidate(session, journal, plan, "context_changed")

    @classmethod
    def propose(
        cls,
        session,
        journal,
        run_id,
        text,
        inputs,
        instructions,
        config,
        permissions,
        *,
        hooks=None,
    ):
        previous = cls.latest(session)
        plan = PlanVersion(
            previous.plan_id if previous else uuid4().hex,
            previous.version + 1 if previous else 1,
            run_id,
            session.user_id,
            text,
            inputs,
            session.run_sequence,
            digest(instructions),
            digest(asdict(config)),
            digest(permissions["rules"]),
            digest([asdict(message) for message in session.history]),
            status="invalidated" if inputs.error else "pending",
            reason=inputs.error,
            skills=tuple(b.source_id for b in session.context_snapshot.skills)
            if session.context_snapshot
            else (),
            hooks=hooks,
        )
        return cls.save(session, journal, plan)

    @classmethod
    def revise(cls, session, journal, ref, text):
        plan = cls.select(session, ref)
        if plan.execution_run_id or plan.status != "pending":
            raise PlanError("plan_not_pending", "Only an unused pending plan can be revised.")
        if not text.strip() or len(text.encode()) > 128 * 1024:
            raise PlanError("plan_invalid_text", "Plan text must be nonempty and at most 128 KiB.")
        cls.invalidate(session, journal, plan, "revised")
        return cls.save(session, journal, replace(plan, version=plan.version + 1, text=text))

    @classmethod
    def reject(cls, session, journal, ref):
        plan = cls.select(session, ref)
        if plan.status == "rejected":
            return plan
        if plan.execution_run_id or plan.status != "pending":
            raise PlanError("plan_not_pending", "Only an unused pending plan can be rejected.")
        return cls.save(session, journal, replace(plan, status="rejected", reason="user_rejected"))

    @classmethod
    async def check(
        cls,
        session,
        journal,
        plan,
        workspace,
        instructions,
        config,
        permissions,
        *,
        executing=False,
        hooks=None,
    ):
        reason = None
        if session.interrupted or not session.usable:
            reason = "session_interrupted"
        elif (
            (plan.execution_revision or plan.context_revision + 1)
            if executing
            else plan.context_revision
        ) != session.run_sequence:
            reason = "context_changed"
        elif not executing and plan.context_digest != digest([asdict(m) for m in session.history]):
            reason = "context_changed"
        elif plan.instructions != digest(instructions):
            reason = "instructions_changed"
        elif plan.configuration != digest(asdict(config)):
            reason = "configuration_changed"
        elif plan.permissions != digest(permissions["rules"]):
            reason = "permissions_changed"
        elif plan.hooks != hooks:
            reason = "hooks_changed"
        else:
            from omniassistant.services.workspace.plan_inputs import verify_inputs

            try:
                async with asyncio.timeout(config.tool_timeout_s):
                    reason = await verify_inputs(workspace, plan.inputs)
            except TimeoutError:
                reason = "input_check_timeout"
        if reason:
            cls.invalidate(session, journal, plan, reason)
            raise PlanError(
                "plan_stale", f"Plan is no longer valid: {reason}. Generate a new plan."
            )

    @classmethod
    async def claim(
        cls,
        session,
        journal,
        ref,
        run_id,
        workspace,
        instructions,
        config,
        permissions,
        *,
        same_run=False,
        hooks=None,
    ):
        plan = cls.select(session, ref)
        if plan.execution_run_id:
            raise PlanError(
                "plan_already_used", f"Plan already assigned to Run {plan.execution_run_id}."
            )
        if plan.status != "pending":
            raise PlanError("plan_not_pending", f"Plan is {plan.status}; generate a new plan.")
        await cls.check(
            session, journal, plan, workspace, instructions, config, permissions, hooks=hooks
        )
        # One append binds approval and consumption. A crash cannot make this grant reusable.
        return cls.save(
            session,
            journal,
            replace(
                plan,
                status="approved",
                execution_run_id=run_id,
                execution_revision=session.run_sequence + int(not same_run),
            ),
        )
