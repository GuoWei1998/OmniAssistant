"""Explicitly opt in: OMNIASSISTANT_LIVE_TEST=1 uv run pytest -m live -q."""

import asyncio
import os
from uuid import uuid4

import pytest
from helpers import Approval

from omniassistant.config import Settings
from omniassistant.models import RunConfig, Session
from omniassistant.providers.deepseek import DeepSeekProvider
from omniassistant.runtime import AgentRuntime
from omniassistant.tools.base import ToolRegistry
from omniassistant.tools.files import ReadFile


@pytest.mark.live
@pytest.mark.skipif(os.getenv("OMNIASSISTANT_LIVE_TEST") != "1", reason="Live API test is opt-in")
@pytest.mark.parametrize("thinking", [False, True], ids=["non-thinking", "thinking"])
def test_deepseek_reads_a_real_file(tmp_path, thinking):
    async def scenario():
        settings = Settings.load()
        marker = uuid4().hex
        (tmp_path / "verification.txt").write_text(marker)
        registry = ToolRegistry()
        registry.register(ReadFile())
        provider = DeepSeekProvider(
            settings.api_key,
            settings.base_url,
            thinking=thinking,
            context_window=settings.context_window,
        )
        observed = []
        try:
            result = await AgentRuntime(
                provider, registry, Approval(False), observer=observed.append
            ).run(
                Session(tmp_path),
                "Use read_file to read verification.txt and reply with its exact "
                "contents. Do not guess.",
                RunConfig(model=settings.model, max_steps=4),
            )
        finally:
            await provider.aclose()
        assert result.status == "completed"
        assert marker in result.final_text
        assert any(event["type"] == "tool.finished" for event in observed)
        if thinking:
            requests = [event for event in observed if event["type"] == "model.requested"]
            responses = [event for event in observed if event["type"] == "model.responded"]
            state = responses[0]["data"]["response"]["message"]["provider_state"]
            # Empty reasoning_content is valid; test lossless replay rather than its length.
            assert "reasoning_content" in state
            assert any(
                message["provider_state"] == state
                for request in requests[1:]
                for message in request["data"]["request"]["messages"]
                if message["role"] == "assistant"
            )

    asyncio.run(scenario())
