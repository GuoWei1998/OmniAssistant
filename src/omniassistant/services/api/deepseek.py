"""DeepSeek Chat Completions adapter with no implicit retries.

Protocol reference: https://api-docs.deepseek.com/guides/tool_calls/
"""

import math
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from omniassistant.contracts.messages import (
    Message,
    ModelCapabilities,
    ModelRequest,
    ModelResponse,
    ToolCall,
    Usage,
)
from omniassistant.errors import ModelError


def wire_message(message: Message) -> dict:
    value = {"role": message.role, "content": message.content}
    if message.role == "assistant":
        if "reasoning_content" in message.provider_state:
            value["reasoning_content"] = message.provider_state["reasoning_content"]
        if message.tool_calls:
            value["tool_calls"] = [
                {
                    "id": call.call_id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments_json},
                }
                for call in message.tool_calls
            ]
    if message.tool_call_id is not None:
        value["tool_call_id"] = message.tool_call_id
    return value


def retry_delay(value: str | None) -> float:
    if not value:
        return 0
    try:
        seconds = float(value)
        return max(0, seconds) if math.isfinite(seconds) else 0
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0


def model_capabilities(model: str, context_window: int) -> ModelCapabilities:
    """Static capability metadata, available without credentials or a client."""
    known = {"deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash"}
    return ModelCapabilities(model in known, context_window)


class DeepSeekProvider:
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        *,
        context_window: int = 1_000_000,
        thinking: bool = False,
        client: httpx.AsyncClient | None = None,
    ):
        if not api_key.strip():
            raise ValueError("Set OMNIASSISTANT_API_KEY or DEEPSEEK_API_KEY first.")
        try:
            url = httpx.URL(base_url)
        except httpx.InvalidURL as error:
            raise ValueError("Invalid model base URL.") from error
        if (
            url.scheme not in {"https", "http"}
            or not url.host
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise ValueError("Invalid model base URL.")
        if context_window <= 0:
            raise ValueError("context_window must be positive.")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.context_window = context_window
        self.thinking = thinking
        # trust_env=False keeps credentials away from ambient proxy configuration.
        self.client = client or httpx.AsyncClient(timeout=None, trust_env=False)
        self._owns_client = client is None

    def capabilities(self, model: str) -> ModelCapabilities:
        return model_capabilities(model, self.context_window)

    async def aclose(self):
        if self._owns_client:
            await self.client.aclose()

    async def complete(self, request: ModelRequest) -> ModelResponse:
        body = {
            "model": request.model,
            "messages": [wire_message(message) for message in request.messages],
            "max_tokens": request.max_output_tokens,
            "stream": False,
            "thinking": {"type": "enabled" if self.thinking else "disabled"},
        }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]
        try:
            response = await self.client.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self._api_key}"},
                json=body,
            )
        except httpx.TransportError as error:
            # Do not include exception text: URLs or headers may contain credentials.
            raise ModelError("connection", "Model connection failed.", retryable=True) from error
        if response.is_error:
            status = response.status_code
            if status == 401:
                raise ModelError(
                    "authentication",
                    "DeepSeek authentication failed (HTTP 401). Check that your API key was "
                    "issued for the configured API endpoint. For api.deepseek.com, create or "
                    "copy a key from platform.deepseek.com and update OMNIASSISTANT_API_KEY "
                    "in .env. Existing process environment variables take priority over .env.",
                )
            code = "http_error"
            try:
                detail = response.json().get("error", {})
                marker = str(detail.get("code", "")) + str(detail.get("message", ""))
                if "context" in marker.lower() and any(
                    word in marker.lower() for word in ("length", "exceed", "limit")
                ):
                    code = "context_budget"
            except (ValueError, AttributeError):
                pass
            raise ModelError(
                code,
                f"DeepSeek returned HTTP {status}.",
                retryable=status in {429, 500, 502, 503, 504},
                retry_after_s=retry_delay(response.headers.get("retry-after")),
            )
        try:
            return self._parse(response.json())
        except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
            raise ModelError("protocol", "Invalid DeepSeek response.") from error

    @staticmethod
    def _parse(data: dict) -> ModelResponse:
        choice = data["choices"][0]
        finish = choice["finish_reason"]
        if finish not in {"stop", "tool_calls", "length"}:
            raise ValueError("Unsupported finish reason")
        raw = choice["message"]
        if raw.get("role") != "assistant":
            raise ValueError("Expected assistant")
        content = raw.get("content") or ""
        if not isinstance(content, str):
            raise ValueError("Expected text")
        calls = (
            ()
            if finish == "length"
            else tuple(
                ToolCall(call["id"], call["function"]["name"], call["function"]["arguments"])
                for call in raw.get("tool_calls") or []
            )
        )
        state = {}
        if raw.get("reasoning_content") is not None:
            if not isinstance(raw["reasoning_content"], str):
                raise ValueError("Expected reasoning text")
            state["reasoning_content"] = raw["reasoning_content"]
        usage = data.get("usage") or {}

        def counter(name):
            value = usage.get(name)
            return value if type(value) is int and value >= 0 else None

        return ModelResponse(
            Message("assistant", content, calls, provider_state=state),
            finish,
            Usage(
                counter("prompt_tokens"),
                counter("completion_tokens"),
                counter("prompt_cache_hit_tokens"),
            ),
        )
