"""Model response validation and retry handling."""

import asyncio
import time
from dataclasses import asdict

from omniassistant.contracts.messages import ModelProvider, ModelRequest, ModelResponse
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import ModelError
from omniassistant.events import RunEvents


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


class ModelGateway:
    def __init__(self, provider: ModelProvider):
        self.provider = provider

    async def complete(
        self,
        request: ModelRequest,
        config: RunConfig,
        events: RunEvents,
        step: int | None,
        *,
        budget=None,
    ) -> ModelResponse:
        for attempt in range(config.max_retries + 1):
            key = budget.reserve(events.run_id, request) if budget else None
            sent = False
            started = time.monotonic()
            try:
                events.emit(
                    "model.requested",
                    {"attempt": attempt + 1, "request": asdict(request), "usage_id": key},
                    step,
                )
                async with asyncio.timeout(config.model_timeout_s):
                    sent = True
                    response = await self.provider.complete(request)
                if budget:
                    budget.settle(key, response.usage)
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
                        "usage_id": key,
                    },
                    step,
                )
                return response
            finally:
                if budget:
                    budget.settle(key, sent=sent)
            events.emit(
                "model.failed",
                {
                    "attempt": attempt + 1,
                    "code": failure.code,
                    "message": str(failure),
                    "usage_id": key,
                    "duration_ms": (time.monotonic() - started) * 1000,
                },
                step,
            )
            if not failure.retryable or attempt == config.max_retries:
                raise failure
            await asyncio.sleep(max(2**attempt, failure.retry_after_s))
        raise AssertionError("Unreachable retry state")
