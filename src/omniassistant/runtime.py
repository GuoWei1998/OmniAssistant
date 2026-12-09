"""The agent loop owns history and termination; tools own side effects."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from uuid import uuid4

from omniassistant.context import ContextManager
from omniassistant.context.instructions import load_instructions
from omniassistant.errors import (
    ContextLimitError,
    EventLogError,
    ExecutionError,
    ModelError,
    ToolError,
)
from omniassistant.events import EventSink, JsonlEventSink, RunEvents
from omniassistant.execution import ExecutionWorkspace
from omniassistant.models import (
    ApprovalHandler,
    Message,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    RunConfig,
    RunResult,
    Session,
    ToolContext,
    Usage,
)
from omniassistant.session_store import INTERRUPTED, SessionStore
from omniassistant.tools.base import ToolRegistry
from omniassistant.tools.executor import ToolExecutor


def validate_response(response: ModelResponse):
    if response.finish_reason == "length":
        return
    message = response.message
    if message.role != "assistant" or (not message.content.strip() and not message.tool_calls):
        raise ModelError("protocol", "Model returned an empty or invalid assistant message.")
    ids = set()
    for call in message.tool_calls:
        if (
            not isinstance(call.call_id, str)
            or not call.call_id
            or len(call.call_id) > 512
            or call.call_id in ids
            or not isinstance(call.name, str)
            or not call.name
            or not isinstance(call.arguments_json, str)
        ):
            raise ModelError("protocol", "Model returned invalid or duplicate tool call IDs.")
        ids.add(call.call_id)
    expected = "tool_calls" if message.tool_calls else "stop"
    if response.finish_reason != expected:
        raise ModelError("protocol", "Model finish reason does not match its response.")


class AgentRuntime:
    def __init__(
        self,
        provider: ModelProvider,
        registry: ToolRegistry,
        approval: ApprovalHandler,
        *,
        include_global_instructions: bool = True,
        session_directory: Path | None = None,
        run_directory: Path | None = None,
        observer: Callable[[dict], None] | None = None,
        sink_factory: Callable[[Path], EventSink] = JsonlEventSink,
        execution_factory: Callable[[Session, RunEvents], ExecutionWorkspace] | None = None,
    ):
        self.include_global_instructions = include_global_instructions
        self.run_directory = run_directory
        self.session_directory = session_directory
        self.provider = provider
        self.registry = registry
        self.registry.freeze()
        self.approval = approval
        self.observer = observer
        self.sink_factory = sink_factory
        self.execution_factory = execution_factory
        self._running = False

    def context(self, session, config, environment):
        if session.instructions is None:
            session.instructions = load_instructions(
                session.workspace, self.include_global_instructions
            )
        return ContextManager(
            session.workspace,
            self.provider.capabilities(config.model).context_window,
            environment=environment,
            session=session,
        )

    async def run(
        self,
        session: Session,
        task: str,
        config: RunConfig,
        *,
        compact_focus: str | None = None,
        run_id: str | None = None,
    ) -> RunResult:
        if self._running:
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
        store = SessionStore(
            self.session_directory or session.workspace / ".omniassistant/sessions"
        )
        additions = [Message("user", INTERRUPTED)] if session.interrupted else []
        if compact_focus is None:
            additions.append(Message("user", task))
        history = [*session.history, *additions]
        session.model = config.model
        steps, usage = 0, Usage()
        has_usage = False
        final_text, error_message = "", None
        status, reason = "failed", "internal_error"
        sink = None
        events = None
        pending_batch = False
        journal = None
        context = None
        execution = None
        export_path = None
        self._running = True
        try:
            sink = self.sink_factory(path)
            events = RunEvents(sink, session.session_id, run_id, self.observer)
            if self.execution_factory is not None:
                execution = self.execution_factory(session, events)
            events.emit(
                "run.started",
                {
                    "task": task,
                    "workspace": str(session.workspace),
                    "user_id": session.user_id,
                    "config": asdict(config),
                    "environment": execution.label if execution else "local",
                },
            )
            executor = ToolExecutor(self.registry, self.approval, events)
            context = self.context(session, config, execution.label if execution else "local")
            tools = self.registry.schemas()
            journal = store.acquire(session)
            store.start(session, run_id, additions)
            session.interrupted = False

            def record(kind, **fields):
                store.append(session.session_id, kind, **fields)

            async def complete(request):
                nonlocal usage, has_usage
                response = await self._complete(request, config, events, step)
                usage = usage.plus(response.usage) if has_usage else response.usage
                has_usage = True
                return response

            def emit(kind, data):
                events.emit(kind, data, step)

            step = None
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

            step_range = range(1, config.max_steps + 1) if compact_focus is None else ()
            for step in step_range:
                steps = step
                events.emit("step.started", {}, step)
                started = time.monotonic()
                step_status = "failed"
                step_reason = "internal_error"
                try:
                    response = await context.complete_step(
                        history, tools, config, complete, record, emit
                    )
                    if response.finish_reason == "length":
                        status, reason, step_status = "limited", "output_tokens", "limited"
                        step_reason = "output_tokens"
                        break
                    history.append(response.message)
                    if response.message.content:
                        final_text = response.message.content
                    if not response.message.tool_calls:
                        record("messages", messages=[asdict(response.message)])
                        status, reason, step_status = "completed", "stop", "completed"
                        step_reason = "stop"
                        break
                    pending_batch = True
                    tool_context = ToolContext(
                        session.workspace,
                        session.session_id,
                        run_id,
                        step,
                        config.tool_timeout_s,
                        config.max_file_bytes,
                        config.max_result_bytes,
                        execution,
                    )
                    results = await executor.execute_batch(
                        response.message.tool_calls, tool_context
                    )
                    batch = [result.message() for result in results]
                    record("messages", messages=[asdict(m) for m in [response.message, *batch]])
                    history.extend(batch)
                    pending_batch = False
                    if any(result.status == "cancelled" for result in results):
                        raise asyncio.CancelledError
                    step_status = "completed"
                    step_reason = "tools_settled"
                except ContextLimitError:
                    step_status, step_reason = "limited", "context_budget"
                    raise
                except ModelError as error:
                    step_status = "limited" if error.code == "context_budget" else "failed"
                    step_reason = error.code
                    raise
                except asyncio.CancelledError:
                    step_status, step_reason = "cancelled", "user_cancelled"
                    raise
                except EventLogError:
                    step_reason = "log_error"
                    raise
                except ExecutionError as error:
                    step_reason = error.code
                    raise
                finally:
                    events.emit(
                        "step.finished",
                        {
                            "status": step_status,
                            "reason": step_reason,
                            "duration_ms": (time.monotonic() - started) * 1000,
                        },
                        step,
                    )
            else:
                if compact_focus is None:
                    status, reason = "limited", "max_steps"
            if execution is not None and status == "completed" and compact_focus is None:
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
            if pending_batch:
                session.usable = False
            if session.usable:
                session.history = history
            result = RunResult(
                run_id,
                status,
                reason,
                steps,
                usage,
                str(path),
                final_text,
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
                        store.append(
                            session.session_id,
                            "finished",
                            run_id=run_id,
                            last_usage=asdict(session.last_usage),
                        )
                except Exception:
                    session.usable = False
                    result = RunResult(
                        run_id,
                        "failed",
                        "log_error",
                        steps,
                        usage,
                        str(path),
                        final_text,
                        "Could not record run completion.",
                        export_path,
                    )
            if journal is not None:
                try:
                    session.journal_size = journal.seek(0, 2)
                finally:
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
            self._running = False
        return result

    async def _complete(
        self, request: ModelRequest, config: RunConfig, events: RunEvents, step: int | None
    ) -> ModelResponse:
        for attempt in range(config.max_retries + 1):
            events.emit(
                "model.requested", {"attempt": attempt + 1, "request": asdict(request)}, step
            )
            started = time.monotonic()
            try:
                async with asyncio.timeout(config.model_timeout_s):
                    response = await self.provider.complete(request)
                validate_response(response)
            except TimeoutError:
                failure = ModelError("model_timeout", "Model request timed out.", retryable=True)
            except ModelError as error:
                failure = error
            else:
                events.emit(
                    "model.responded",
                    {
                        "attempt": attempt + 1,
                        "response": asdict(response),
                        "duration_ms": (time.monotonic() - started) * 1000,
                    },
                    step,
                )
                return response
            events.emit(
                "model.failed",
                {
                    "attempt": attempt + 1,
                    "code": failure.code,
                    "message": str(failure),
                    "duration_ms": (time.monotonic() - started) * 1000,
                },
                step,
            )
            if not failure.retryable or attempt == config.max_retries:
                raise failure
            await asyncio.sleep(max(2**attempt, failure.retry_after_s))
        raise AssertionError("Unreachable retry state")
