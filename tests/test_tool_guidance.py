"""Request capability facts track the mode, tool set and declared environment."""

import asyncio
import json

from helpers import Approval, FakeProvider, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.context import ContextManager
from omniassistant.contracts.messages import Message
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def capabilities(request):
    text = request.messages[0].content
    return json.loads(
        text.split("Current host capabilities (for this request): ")[1].split("\n")[0]
    )


def test_capabilities_follow_current_mode_not_old_history(tmp_path):
    session = Session(tmp_path)
    session.history = [Message("assistant", "Earlier Plan did not permit commands.")]
    context = ContextManager(tmp_path, 1000000, session=session, mode="plan")
    tools = coding_tools().schemas()
    reads = tuple(t for t in tools if t.name in {"read_file", "search_code"})
    before = context.build(session.history, reads, RunConfig())
    assert "execute_command" not in capabilities(before)["available_tools"]
    context.mode = "execute"
    after = context.build(session.history, tools, RunConfig())
    assert capabilities(after)["mode"] == "execute"
    assert "execute_command" in capabilities(after)["available_tools"]
    assert capabilities(after)["network"] == "unverified"
    assert after.messages[1].content == session.history[0].content


def test_evaluation_declares_network_isolation(tmp_path):
    context = ContextManager(tmp_path, 1000000, environment="evaluation")
    request = context.build([], coding_tools().schemas(), RunConfig())
    assert capabilities(request)["network"] == "isolated"


def test_public_query_tool_request_still_obeys_host_denial(tmp_path):
    provider = FakeProvider(
        response(
            call(
                "execute_command", {"argv": ["curl", "--max-time", "5", "https://example.invalid"]}
            )
        ),
        response(text="Request denied; no network result available."),
    )
    approval = Approval(False)
    engine = build_engine(provider, coding_tools(), approval, include_global_instructions=False)
    result = asyncio.run(
        engine.submit(Session(tmp_path), TaskIntent("Query public information", RunConfig()))
    )
    assert result.status == "completed" and len(approval.requests) == 1
    tool = json.loads(provider.requests[-1].messages[-1].content)
    assert tool["error_code"] == "approval_denied"
    assert "host present any required approval" in provider.requests[0].messages[0].content
