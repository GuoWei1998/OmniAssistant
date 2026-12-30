"""The agent loop owns history and termination; tools own side effects."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

from omniassistant.context import ContextManager
from omniassistant.context.providers import ContextAssembler, RulesProvider
from omniassistant.contracts.hooks import HookContext
from omniassistant.contracts.messages import ModelProvider, Usage
from omniassistant.contracts.modes import RunMode, tool_available
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.plans import PlanRef
from omniassistant.contracts.requests import CompactIntent, ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import ResolvedConfig, RunConfig, RunResult
from omniassistant.contracts.tasks import AgentRunnerPort, TaskLimits, TaskRef
from omniassistant.contracts.workspace import ExecutionWorkspace
from omniassistant.errors import (
    ContextLimitError,
    ContextSourceError,
    EventLogError,
    ExecutionError,
    ModelError,
    ToolError,
)
from omniassistant.events import EventSink, RunEvents
from omniassistant.hooks import HookError, HookRegistry, HookRunner
from omniassistant.permissions.protocol import ApprovalHandler
from omniassistant.permissions.service import PermissionService
from omniassistant.plans import PlanError, PlanService
from omniassistant.runtime.plan_workflow import PlanWorkflow
from omniassistant.runtime.query_loop import query_loop
from omniassistant.runtime.run_context import RunContext
from omniassistant.services.api.model_gateway import ModelGateway
from omniassistant.services.workspace.phased import PhasedWorkspace
from omniassistant.services.workspace.plan_inputs import ConfirmedPlanWorkspace, PlanningWorkspace
from omniassistant.sessions.service import SessionRepository, SessionWrite
from omniassistant.sessions.transcript import Session
from omniassistant.skills import SkillCatalog, SkillError
from omniassistant.state.store import StateStore
from omniassistant.tasks.budget import RunBudget
from omniassistant.tasks.manager import ChildResources, TaskManager
from omniassistant.tools.base import ToolRegistry
from omniassistant.tools.executor import ToolExecutor
from omniassistant.tools.scheduler import ToolScheduler


class QueryEngine:
    def __init__(
        self,
        provider: ModelProvider,
        registry: ToolRegistry,
        approval: ApprovalHandler,
        *,
        include_global_instructions: bool = True,
        session_directory: Path | None = None,
        repository_factory: Callable[[Path], SessionRepository],
        run_directory: Path | None = None,
        observer: Callable[[dict], None] | None = None,
        sink_factory: Callable[[Path], EventSink],
        execution_factory: Callable[[Session, RunEvents], ExecutionWorkspace],
        permissions: PermissionService | None = None,
        approval_timeout_s: float = 300,
        plan_reviewer=None,
        plan_review_timeout_s: float | None = 300,
        skill_catalog: SkillCatalog | None = None,
        context_providers: tuple | None = None,
        hooks: HookRegistry | None = None,
        task_limits: TaskLimits | None = None,
        agent_runner: AgentRunnerPort | None = None,
        shared_budget: RunBudget | None = None,
        ancestry: TaskRef | None = None,
        role_instructions: str = "",
    ):
        self.task_limits, self.agent_runner = task_limits, agent_runner
        self.shared_budget, self.ancestry = shared_budget, ancestry
        self.role_instructions = role_instructions
        self.hooks = hooks if hooks is not None else HookRegistry()
        self.include_global_instructions = include_global_instructions
        self.skill_catalog = skill_catalog if skill_catalog is not None else SkillCatalog()
        self.context_assembler = ContextAssembler(
            tuple(context_providers)
            if context_providers is not None
            else (RulesProvider(include_global_instructions),),
            self.skill_catalog,
        )
        self.run_directory = run_directory
        self.session_directory = session_directory
        self.repository_factory = repository_factory
        self.provider = provider
        self.gateway = ModelGateway(provider)
        self.registry = registry
        self.registry.freeze()
        self.approval = approval
        self.permissions = permissions if permissions is not None else PermissionService()
        self.approval_timeout_s = approval_timeout_s
        if plan_review_timeout_s is not None:
            import math

            if (
                type(plan_review_timeout_s) not in (int, float)
                or not math.isfinite(plan_review_timeout_s)
                or plan_review_timeout_s <= 0
            ):
                raise ValueError("Plan review timeout must be positive or None.")
        self.plan_review_timeout_s = plan_review_timeout_s
        self.plan_reviewer = plan_reviewer
        self.observer = observer
        self.sink_factory = sink_factory
        self.execution_factory = execution_factory
        self.state = StateStore()
        self._active: tuple[str, asyncio.Task] | None = None

    @property
    def hooks(self):
        return self._hooks

    @hooks.setter
    def hooks(self, value):
        if not isinstance(value, HookRegistry) or getattr(self, "_active", None) is not None:
            raise ValueError("Hooks must be a registry and can only change while idle.")
        self._hooks = value

    def context(self, session, config, environment, *, mode: RunMode = "execute", skills=()):
        if self._active is None or session.context_snapshot is None:
            snapshot = self.context_assembler.assemble(session.workspace, skills)
            if self._active is not None:
                session.context_snapshot = snapshot
        else:
            snapshot = session.context_snapshot
        session.instructions = snapshot.instructions()
        return ContextManager(
            session.workspace,
            min(self.provider.capabilities(config.model).context_window, config.context_window),
            environment=environment,
            session=session,
            mode=mode,
            snapshot=snapshot,
            role_instructions=self.role_instructions,
        )

    def current_instructions(self, session):
        """Verification reads fresh sources without replacing the fixed model input."""
        ids = (
            tuple(b.source_id for b in session.context_snapshot.skills)
            if session.context_snapshot
            else ()
        )
        try:
            return self.context_assembler.assemble(
                session.workspace, ids, verify=True
            ).instructions()
        except (SkillError, ContextLimitError, ContextSourceError, OSError):
            return "[Context sources changed or became unavailable.]"

    def cancel(self, run_id: str) -> bool:
        if self._active is None or self._active[0] != run_id:
            return False
        return self._active[1].cancel()

    def _observe(self, event: dict):
        self.state.dispatch(event)
        if self.observer is not None:
            self.observer(event)

    async def submit(self, session: Session, intent: TaskIntent) -> RunResult:
        return await self._execute(
            session,
            intent.task,
            intent.config,
            intent.run_id,
            None,
            intent.configuration,
            intent.permission_rules,
            intent.mode,
            skills=intent.skills,
        )

    async def compact(self, session: Session, intent: CompactIntent) -> RunResult:
        return await self._execute(
            session,
            "",
            intent.config,
            intent.run_id,
            intent.focus,
            intent.configuration,
            skills=intent.skills,
        )

    async def confirm_plan(self, session: Session, intent: ConfirmPlanIntent) -> RunResult:
        return await self._execute(
            session,
            "",
            intent.config,
            intent.run_id,
            None,
            intent.configuration,
            intent.permission_rules,
            confirmation=intent.plan,
            skills=intent.skills,
        )

    def set_mode(self, session, mode):
        """Trusted idle-host action; leaving planning abandons its unexecuted grant."""
        from omniassistant.contracts.modes import ModeState, validate_mode

        validate_mode(mode)

        def change(journal):
            latest = PlanService.latest(session)
            if (
                mode == "execute"
                and latest
                and (latest.execution_run_id is None or latest.status == "invalidated")
            ):
                PlanService.invalidate(session, journal, latest, "user_exited_plan")
            state = ModeState(mode, "planning" if mode == "plan" else "executing")
            journal.change_mode(state)
            return state

        return self._review_plan(session, change)

    def get_plan(self, session, ref=None):
        plan = session.plans.get((ref.plan_id, ref.version)) if ref else PlanService.latest(session)
        if plan is None or plan.owner_id != session.user_id:
            raise PlanError("plan_not_found", "No such plan in this session.")
        return plan

    def revise_plan(self, session, ref, text):
        return self._review_plan(
            session, lambda journal: PlanService.revise(session, journal, ref, text)
        )

    def reject_plan(self, session, ref):
        return self._review_plan(session, lambda journal: PlanService.reject(session, journal, ref))

    def invalidate_plan(self, session, ref, reason):
        """Trusted host control, used to replay a Web cancellation before the next Run."""
        return self._review_plan(
            session,
            lambda journal: PlanService.invalidate(
                session,
                journal,
                PlanService.select(session, ref),
                reason,
            ),
        )

    def _review_plan(self, session, action):
        if self._active or session.interrupted or not session.usable:
            raise PlanError(
                "plan_session_unavailable", "Resume a usable, idle session to review a plan."
            )
        store = self.repository_factory(
            self.session_directory or session.workspace / ".omniassistant/sessions"
        )
        journal = SessionWrite(store, session)
        try:
            return action(journal)
        except EventLogError:
            session.usable = False
            raise
        finally:
            journal.close()

    async def _execute(
        self,
        session: Session,
        task: str,
        config: RunConfig,
        run_id: str | None,
        compact_focus: str | None,
        configuration: ResolvedConfig | None,
        permission_rules: tuple[PermissionRule, ...] = (),
        mode: RunMode = "execute",
        confirmation: PlanRef | None = None,
        skills: tuple[str, ...] = (),
    ) -> RunResult:
        configuration = configuration or ResolvedConfig.supplied(config)
        if configuration.values != config:
            raise ValueError("Execution configuration does not match its snapshot.")
        if self._active is not None:
            raise ValueError("This runtime already has an active run.")
        if not session.usable:
            raise ValueError("Session has an unknown tool outcome; start a new session.")
        if compact_focus is None and confirmation is None and not task.strip():
            raise ValueError("Task must not be empty.")
        if session.model is not None and session.model != config.model:
            raise ValueError("Start a new session to change the model.")
        self.skill_catalog.select(skills)
        capabilities = self.provider.capabilities(config.model)
        if not capabilities.native_tool_calling:
            raise ValueError(f"Unsupported tool-calling model: {config.model}")
        run_id = uuid4().hex if run_id is None else run_id
        if confirmation is not None and any(
            run_id in (p.source_run_id, p.execution_run_id) for p in session.plans.values()
        ):
            raise PlanError("plan_run_id_conflict", "Plan execution requires a new Run ID.")
        if (
            not run_id
            or len(run_id) > 64
            or not all(c.isascii() and (c.isalnum() or c in "-_") for c in run_id)
        ):
            raise ValueError("Invalid run ID")
        path = (
            (self.run_directory or session.workspace / ".omniassistant/runs")
            / run_id
            / "events.jsonl"
        )
        store = self.repository_factory(
            self.session_directory or session.workspace / ".omniassistant/sessions"
        )
        history = session.history
        state = RunContext()
        error_message = None
        status, reason = "failed", "internal_error"
        sink = None
        events = None
        journal = None
        context = None
        execution = None
        export_path = None
        run_started = False
        workflow = None
        plan_inputs = None
        plan = None
        hooks = None
        tasks = None
        budget = self.shared_budget or (RunBudget(self.task_limits) if self.task_limits else None)
        task_handle = asyncio.current_task()
        assert task_handle is not None
        self._active = (run_id, task_handle)
        try:
            snapshot = self.context_assembler.assemble(session.workspace, skills)
            session.context_snapshot = snapshot
            session.instructions = snapshot.instructions()
            session.last_estimate = None
            sink = self.sink_factory(path)
            events = RunEvents(sink, session.session_id, run_id, self._observe)
            hooks = HookRunner(self.hooks, events)
            journal = SessionWrite(store, session)
            execution = self.execution_factory(session, events)
            if confirmation is not None:
                instructions = self.current_instructions(session)
                plan = await PlanService.claim(
                    session,
                    journal,
                    confirmation,
                    run_id,
                    execution,
                    instructions,
                    config,
                    self.permissions.snapshot(permission_rules),
                    hooks=self.hooks.digest,
                )
                task = (
                    f"Execute confirmed plan {plan.plan_id} version {plan.version}.\n"
                    f"Tool permissions and approvals still apply.\n\n{plan.text}"
                )
                input_workspace = execution

                async def verify_before_mutation():
                    try:
                        await PlanService.check(
                            session,
                            journal,
                            plan,
                            input_workspace,
                            self.current_instructions(session),
                            config,
                            self.permissions.snapshot(permission_rules),
                            executing=True,
                            hooks=self.hooks.digest,
                        )
                    except PlanError as error:
                        raise ExecutionError(error.code, str(error)) from error

                execution = ConfirmedPlanWorkspace(execution, verify_before_mutation)
            elif mode == "execute" and compact_focus is None:
                pending = PlanService.latest(session)
                if pending and (
                    (pending.execution_run_id is None or pending.status == "invalidated")
                    and pending.reason != "user_exited_plan"
                ):
                    raise PlanError(
                        "plan_confirmation_required",
                        "This session has a plan. Confirm its exact version, "
                        "generate a new plan, or start a new session.",
                    )
            if self.plan_reviewer is not None and compact_focus is None and confirmation is None:
                execution = PhasedWorkspace(execution)
                workflow = PlanWorkflow(
                    self,
                    session,
                    journal,
                    events,
                    run_id,
                    config,
                    permission_rules,
                    execution,
                    mode,
                )
                mode = workflow.mode
            if mode == "plan":
                if workflow is None:
                    execution = PlanningWorkspace(execution)
            context = self.context(session, config, execution.label, mode=mode)
            context.hooks = hooks
            context.plan_controls = workflow is not None
            tools = tuple(
                tool for tool in self.registry.schemas() if tool_available(mode, tool.name)
            )
            recorded_snapshot = context.snapshot_with_runtime(tools)
            events.emit(
                "run.started",
                {
                    "task": task,
                    "workspace": str(session.workspace),
                    "user_id": session.user_id,
                    "config": asdict(config),
                    "configuration": configuration.snapshot(),
                    "permissions": self.permissions.snapshot(permission_rules, mode=mode),
                    "mode": mode,
                    "confirmed_plan": asdict(confirmation) if confirmation else None,
                    "environment": execution.label,
                    "skills_requested": list(skills),
                    "tool_sources": self.registry.sources(),
                    "context": recorded_snapshot.manifest(),
                    "hooks": {"digest": self.hooks.digest, "items": self.hooks.manifest()},
                    "parent_task": asdict(self.ancestry) if self.ancestry else None,
                },
            )
            if self.task_limits is not None and self.agent_runner is not None:
                tasks = TaskManager(
                    self.agent_runner,
                    self.task_limits,
                    session,
                    config,
                    ChildResources(
                        execution, self.permissions, permission_rules, self.hooks, budget, events
                    ),
                    path.parent,
                    snapshot,
                )
            executor = ToolScheduler(
                ToolExecutor(
                    self.registry,
                    self.approval,
                    events,
                    permissions=self.permissions,
                    task_rules=permission_rules,
                    approval_timeout_s=self.approval_timeout_s,
                    mode=mode,
                    hooks=hooks,
                ),
                workflow=workflow,
            )
            history = journal.start(
                run_id,
                config.model,
                task if compact_focus is None else None,
                configuration=configuration.snapshot(),
                mode=mode,
                context_snapshot=recorded_snapshot.encode(),
            )
            run_started = True
            if confirmation is not None and self.plan_reviewer is not None:
                from omniassistant.contracts.modes import ModeState

                journal.change_mode(ModeState("execute", "executing"))
            record = journal.record

            async def complete(request):
                if snapshot.skills:
                    events.emit(
                        "context.skills_applied",
                        {
                            "skills": [
                                {"id": b.source_id, "digest": b.digest} for b in snapshot.skills
                            ],
                            "snapshot": recorded_snapshot.digest,
                        },
                        state.step or None,
                    )
                response = await self.gateway.complete(
                    request, config, events, state.step or None, budget=budget
                )
                state.add_usage(response.usage)
                return response

            def emit(kind, data):
                events.emit(kind, data, state.step or None)

            context.check_fixed(tools, config)
            await hooks.invoke(
                HookContext(
                    "before_run",
                    session.session_id,
                    run_id,
                    mode,
                    execution.label,
                    data={"task": task, "kind": "compact" if compact_focus is not None else "task"},
                )
            )

            if compact_focus is not None:
                await context.fit(
                    history,
                    tools,
                    config,
                    complete,
                    record,
                    emit,
                    reason="manual",
                    focus=compact_focus,
                )
                context.build(history, tools, config)
                status, reason = "completed", "manual_compact"

            if compact_focus is None:
                status, reason = await query_loop(
                    state,
                    context,
                    history,
                    tools,
                    config,
                    complete,
                    record,
                    emit,
                    events,
                    executor,
                    session,
                    run_id,
                    execution,
                    workflow=workflow,
                    tasks=tasks,
                )
            if workflow:
                mode = workflow.mode
                context.mode = mode
                if status == "completed":
                    await workflow.complete(state.final_text)
            if (
                execution is not None
                and status == "completed"
                and compact_focus is None
                and mode == "execute"
            ):
                try:
                    exported = await execution.export(path.parent / "exports")
                except ExecutionError:
                    raise
                except (OSError, TimeoutError, ToolError) as error:
                    raise ExecutionError(
                        "sandbox_export", f"Could not export workspace files: {error}"
                    ) from error
                export_path = str(exported) if exported else None
            if workflow is None and mode == "plan" and status == "completed":
                plan_inputs = await execution.checkpoint(config.tool_timeout_s)
        except PlanError as error:
            status, reason, error_message = "failed", error.code, str(error)
        except HookError as error:
            status, reason, error_message = "failed", error.code, str(error)
        except asyncio.CancelledError:
            status, reason = "cancelled", "user_cancelled"
        except ContextLimitError as error:
            status, reason, error_message = "limited", "context_budget", str(error)
        except ContextSourceError as error:
            status, reason, error_message = "failed", error.code, str(error)
        except ModelError as error:
            status = "limited" if error.code in {"context_budget", "task_budget"} else "failed"
            reason, error_message = error.code, str(error)
        except ExecutionError as error:
            status, reason, error_message = "failed", error.code, str(error)
        except Exception as error:
            status = "failed"
            reason = "log_error" if isinstance(error, EventLogError) else "internal_error"
            error_message = str(error) if isinstance(error, EventLogError) else type(error).__name__
            # Infrastructure failures may have prevented recording an executed outcome.
            session.usable = False
        finally:
            if tasks is not None:
                try:
                    await tasks.close()
                except asyncio.CancelledError:
                    status, reason = "cancelled", "user_cancelled"
                except Exception:
                    status, reason = "failed", "subagent_cleanup"
                    error_message = "Could not finish child task cleanup."
                    session.usable = False
            if execution is not None:
                cleanup = asyncio.create_task(execution.close())
                try:
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        await cleanup
                        status, reason = "cancelled", "user_cancelled"
                except (ExecutionError, EventLogError) as error:
                    if status != "cancelled":
                        status = "failed"
                        reason = error.code if isinstance(error, ExecutionError) else "log_error"
                    error_message = str(error)
                    session.usable = False
                except Exception as error:
                    if status != "cancelled":
                        status, reason = "failed", "internal_error"
                    error_message = f"Workspace cleanup failed: {type(error).__name__}."
                    session.usable = False
            if state.pending_batch:
                session.usable = False
            result = RunResult(
                run_id,
                status,
                reason,
                state.step,
                (
                    budget.usage(run_id if self.ancestry else None)
                    if budget
                    else state.usage or Usage()
                ),
                str(path),
                state.final_text,
                error_message,
                export_path,
                usage_report=budget.report(run_id, root=self.ancestry is None) if budget else None,
            )
            if context is not None and session.usable:
                result = replace(
                    result, context_report=context.report(history, self.registry.schemas(), config)
                )
            if events is not None:
                try:
                    if confirmation is not None and plan is not None and status != "completed":
                        current = session.plans[(plan.plan_id, plan.version)]
                        if current.status != "invalidated":
                            plan = PlanService.invalidate(
                                session, journal, current, f"execution_{status}"
                            )
                    if workflow is not None:
                        plan = workflow.finalize(status)
                    if (
                        workflow is None
                        and status == "completed"
                        and mode == "plan"
                        and session.usable
                    ):
                        plan = PlanService.propose(
                            session,
                            journal,
                            run_id,
                            state.final_text,
                            plan_inputs,
                            session.instructions or "",
                            config,
                            self.permissions.snapshot(permission_rules),
                            hooks=self.hooks.digest,
                        )
                        events.emit(
                            "plan.proposed",
                            {
                                "plan_id": plan.plan_id,
                                "version": plan.version,
                                "status": plan.status,
                                "reason": plan.reason,
                            },
                        )
                    if plan is not None:
                        current = session.plans[(plan.plan_id, plan.version)]
                        result = replace(result, plan=current.ref, plan_status=current.status)
                    if hooks is not None and run_started:
                        try:
                            await hooks.invoke(
                                HookContext(
                                    "after_run",
                                    session.session_id,
                                    run_id,
                                    workflow.mode if workflow else mode,
                                    execution.label,
                                    step_id=state.step or None,
                                    data={
                                        "status": result.status,
                                        "stop_reason": result.stop_reason,
                                    },
                                )
                            )
                        except asyncio.CancelledError:
                            result = replace(
                                result, status="cancelled", stop_reason="user_cancelled"
                            )
                            if workflow is not None:
                                plan = workflow.finalize("cancelled")
                            elif plan is not None:
                                current = session.plans[(plan.plan_id, plan.version)]
                                if current.status in ("pending", "approved"):
                                    plan = PlanService.invalidate(
                                        session, journal, current, "execution_cancelled"
                                    )
                            if plan is not None:
                                result = replace(result, plan_status=plan.status)
                    events.emit("run.finished", asdict(result))
                    if session.usable and journal is not None and run_started:
                        journal.finish(run_id)
                except Exception:
                    session.usable = False
                    result = RunResult(
                        run_id,
                        "failed",
                        "log_error",
                        state.step,
                        result.usage,
                        str(path),
                        state.final_text,
                        "Could not record run completion.",
                        export_path,
                        usage_report=result.usage_report,
                    )
            if journal is not None:
                journal.close()
            if sink is not None and hasattr(sink, "close"):
                try:
                    sink.close()
                except OSError:
                    session.usable = False
                    result = replace(
                        result,
                        status="failed",
                        stop_reason="log_error",
                        error="Could not close run log.",
                    )
            self._active = None
        return result
