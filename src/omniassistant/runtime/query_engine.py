"""The agent loop owns history and termination; tools own side effects."""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

from omniassistant.context import ContextManager
from omniassistant.context.instructions import load_instructions
from omniassistant.contracts.messages import ModelProvider, Usage
from omniassistant.contracts.modes import RunMode, tool_available
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.requests import CompactIntent, TaskIntent
from omniassistant.contracts.runs import ResolvedConfig, RunConfig, RunResult
from omniassistant.contracts.workspace import ExecutionWorkspace
from omniassistant.errors import (
    ContextLimitError,
    EventLogError,
    ExecutionError,
    ModelError,
    ToolError,
)
from omniassistant.events import EventSink, RunEvents
from omniassistant.permissions.protocol import ApprovalHandler
from omniassistant.permissions.service import PermissionService
from omniassistant.runtime.query_loop import query_loop
from omniassistant.runtime.run_context import RunContext
from omniassistant.services.api.model_gateway import ModelGateway
from omniassistant.services.workspace.read_only import ReadOnlyWorkspace
from omniassistant.sessions.service import SessionRepository, SessionWrite
from omniassistant.sessions.transcript import Session
from omniassistant.state.store import StateStore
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
    ):
        self.include_global_instructions = include_global_instructions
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
        self.observer = observer
        self.sink_factory = sink_factory
        self.execution_factory = execution_factory
        self.state = StateStore()
        self._active: tuple[str, asyncio.Task] | None = None

    def context(self, session, config, environment, *, mode: RunMode = "execute"):
        if session.instructions is None:
            session.instructions = load_instructions(
                session.workspace, self.include_global_instructions
            )
        return ContextManager(
            session.workspace,
            min(self.provider.capabilities(config.model).context_window, config.context_window),
            environment=environment,
            session=session,
            mode=mode,
        )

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
        )

    async def compact(self, session: Session, intent: CompactIntent) -> RunResult:
        return await self._execute(
            session, "", intent.config, intent.run_id, intent.focus, intent.configuration
        )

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
    ) -> RunResult:
        configuration = configuration or ResolvedConfig.supplied(config)
        if configuration.values != config:
            raise ValueError("Execution configuration does not match its snapshot.")
        if self._active is not None:
            raise ValueError("This runtime already has an active run.")
        if not session.usable:
            raise ValueError("Session has an unknown tool outcome; start a new session.")
        if compact_focus is None and not task.strip():
            raise ValueError("Task must not be empty.")
        if session.model is not None and session.model != config.model:
            raise ValueError("Start a new session to change the model.")
        capabilities = self.provider.capabilities(config.model)
        if not capabilities.native_tool_calling:
            raise ValueError(f"Unsupported tool-calling model: {config.model}")
        run_id = uuid4().hex if run_id is None else run_id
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
        task_handle = asyncio.current_task()
        assert task_handle is not None
        self._active = (run_id, task_handle)
        try:
            sink = self.sink_factory(path)
            events = RunEvents(sink, session.session_id, run_id, self._observe)
            execution = self.execution_factory(session, events)
            if mode == "plan":
                execution = ReadOnlyWorkspace(execution)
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
                    "environment": execution.label,
                },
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
                )
            )
            context = self.context(session, config, execution.label, mode=mode)
            tools = tuple(
                tool for tool in self.registry.schemas() if tool_available(mode, tool.name)
            )
            journal = SessionWrite(store, session)
            history = journal.start(
                run_id,
                config.model,
                task if compact_focus is None else None,
                configuration=configuration.snapshot(),
                mode=mode,
            )
            record = journal.record

            async def complete(request):
                response = await self.gateway.complete(request, config, events, state.step or None)
                state.add_usage(response.usage)
                return response

            def emit(kind, data):
                events.emit(kind, data, state.step or None)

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
                )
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
        except asyncio.CancelledError:
            status, reason = "cancelled", "user_cancelled"
        except ContextLimitError as error:
            status, reason, error_message = "limited", "context_budget", str(error)
        except ModelError as error:
            status = "limited" if error.code == "context_budget" else "failed"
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
                state.usage or Usage(),
                str(path),
                state.final_text,
                error_message,
                export_path,
            )
            if context is not None and session.usable:
                result = replace(
                    result, context_report=context.report(history, self.registry.schemas(), config)
                )
            if events is not None:
                try:
                    events.emit("run.finished", asdict(result))
                    if session.usable and journal is not None:
                        journal.finish(run_id)
                except Exception:
                    session.usable = False
                    result = RunResult(
                        run_id,
                        "failed",
                        "log_error",
                        state.step,
                        state.usage or Usage(),
                        str(path),
                        state.final_text,
                        "Could not record run completion.",
                        export_path,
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
