"""Serial tool scheduling and cancellation settlement."""

import asyncio

from omniassistant.contracts.messages import ToolCall
from omniassistant.tools.executor import ToolExecutor, bound_result
from omniassistant.tools.protocol import ToolContext, ToolResult


class ToolScheduler:
    def __init__(self, executor: ToolExecutor):
        self.executor = executor

    async def execute_batch(
        self, calls: tuple[ToolCall, ...], context: ToolContext
    ) -> list[ToolResult]:
        results = []
        for index, call in enumerate(calls):
            try:
                await asyncio.sleep(0)  # Cancellation boundary even for synchronous file work.
                result = await self.executor.execute(call, context)
            except asyncio.CancelledError:
                # Return a complete batch so the runtime can commit protocol-valid history.
                for pending in calls[index:]:
                    result = ToolResult(
                        pending.call_id, "cancelled", {"message": "Run cancelled."}, "cancelled"
                    )
                    self.executor.settle(result, context)
                    results.append(result)
                return results
            result = bound_result(result, context.max_result_bytes)
            self.executor.settle(result, context)
            results.append(result)
        return results
