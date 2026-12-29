"""Serial tool scheduling and cancellation settlement."""

import asyncio

from omniassistant.contracts.messages import ToolCall
from omniassistant.tools.executor import ToolExecutor, bound_result
from omniassistant.tools.protocol import ToolContext, ToolResult


class ToolScheduler:
    def __init__(self, executor: ToolExecutor, workflow=None):
        self.executor = executor
        self.workflow = workflow
        self.cancelled = False

    async def execute_batch(
        self, calls: tuple[ToolCall, ...], context: ToolContext
    ) -> list[ToolResult]:
        results = []
        self.cancelled = False
        for index, call in enumerate(calls):
            dispatched = False
            try:
                await asyncio.sleep(0)  # Cancellation boundary even for synchronous file work.
                if self.workflow and self.workflow.is_control(call.name):
                    result = await self.workflow.prepare(call, context, self.executor)
                    result = bound_result(result, context.max_result_bytes)
                    self.executor.settle(result, context)
                    results.append(result)
                    for pending in calls[index + 1 :]:
                        skipped = ToolResult(
                            pending.call_id,
                            "denied",
                            {
                                "message": (
                                    "Not executed: plan control ends this batch. "
                                    "Request again in the next step."
                                )
                            },
                            "control_boundary",
                        )
                        self.executor.settle(skipped, context)
                        results.append(skipped)
                    return results
                dispatched = True
                result = await self.executor.execute(call, context)
                result = bound_result(result, context.max_result_bytes)
                self.executor.settle(result, context)
                results.append(result)
                await self.executor.notify_after(call, result, context)
            except asyncio.CancelledError:
                self.cancelled = True
                notify_cancelled = dispatched and len(results) == index
                # Return a complete batch so the runtime can commit protocol-valid history.
                for pending in calls[len(results) :]:
                    result = ToolResult(
                        pending.call_id, "cancelled", {"message": "Run cancelled."}, "cancelled"
                    )
                    self.executor.settle(result, context)
                    results.append(result)
                if notify_cancelled:
                    try:
                        await self.executor.notify_after(call, results[index], context)
                    except asyncio.CancelledError:
                        pass
                return results
        return results
