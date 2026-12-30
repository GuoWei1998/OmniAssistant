"""Run the serial model and tool step loop."""

import asyncio
import time
from dataclasses import asdict

from omniassistant.errors import ContextLimitError, EventLogError, ExecutionError, ModelError
from omniassistant.tools.protocol import ToolContext


async def query_loop(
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
    workflow=None,
    tasks=None,
):
    status, reason = "failed", "internal_error"
    for step in range(1, config.max_steps + 1):
        state.step = step
        events.emit("step.started", {}, step)
        started = time.monotonic()
        step_status = "failed"
        step_reason = "internal_error"
        try:
            await asyncio.sleep(0)  # Deliver cancellation before starting a model request.
            if workflow:
                context.mode = workflow.mode
                tools = workflow.schemas(executor.executor.registry)
                executor.executor.mode = workflow.mode
            response = await context.complete_step(history, tools, config, complete, record, emit)
            if response.finish_reason == "length":
                status, reason, step_status = "limited", "output_tokens", "limited"
                step_reason = "output_tokens"
                break
            if response.message.content:
                state.final_text = response.message.content
            if not response.message.tool_calls:
                record("messages", messages=[asdict(response.message)])
                history.append(response.message)
                status, reason, step_status = "completed", "stop", "completed"
                step_reason = "stop"
                break
            state.pending_batch = True
            tool_context = ToolContext(
                session.workspace,
                session.session_id,
                run_id,
                step,
                config.tool_timeout_s,
                config.max_file_bytes,
                config.max_result_bytes,
                execution=execution,
                tasks=tasks,
            )
            results = await executor.execute_batch(response.message.tool_calls, tool_context)
            batch = [result.message() for result in results]
            record("messages", messages=[asdict(m) for m in [response.message, *batch]])
            history.extend([response.message, *batch])
            state.pending_batch = False
            if executor.cancelled or any(result.status == "cancelled" for result in results):
                raise asyncio.CancelledError
            if workflow:
                await workflow.after_batch()
            step_status = "completed"
            step_reason = "tools_settled"
        except ContextLimitError:
            step_status, step_reason = "limited", "context_budget"
            raise
        except ModelError as error:
            step_status = "limited" if error.code in {"context_budget", "task_budget"} else "failed"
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
        status, reason = "limited", "max_steps"
    return status, reason
