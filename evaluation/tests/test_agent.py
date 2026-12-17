import asyncio
import io
import json
from pathlib import Path

from evaluation.agents import omniassistant_agent as adapter
from omniassistant.contracts.messages import Message, ModelCapabilities, ModelResponse, ToolCall


def test_builtin_adapter_runs_real_loop_and_archives_log(tmp_path, monkeypatch):
    closed = []

    class Provider:
        def capabilities(self, model):
            return ModelCapabilities(True, 1000000)

        async def complete(self, request):
            assert "private-global-instruction" not in request.messages[0].content
            assert "benchmark-project-instruction" in request.messages[0].content
            if request.messages[-1].role == "tool":
                return ModelResponse(Message("assistant", "done"), "stop")
            call = ToolCall(
                "write", "write_file", json.dumps({"path": "new.txt", "content": "fix"})
            )
            return ModelResponse(Message("assistant", tool_calls=(call,)), "tool_calls")

        async def aclose(self):
            closed.append(True)

    work = tmp_path / "repo"
    work.mkdir()
    home = tmp_path / "home"
    (home / ".omniassistant").mkdir(parents=True)
    (home / ".omniassistant/AGENTS.md").write_text("private-global-instruction")
    (work / "AGENTS.md").write_text("benchmark-project-instruction")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(work)
    settings = adapter.Settings(
        api_key="test",
        model="test",
        base_url="http://unused",
        thinking=False,
        context_window=1000000,
    )
    monkeypatch.setattr(adapter.Settings, "load", lambda *_: settings)
    monkeypatch.setattr(adapter, "DeepSeekProvider", lambda *a, **kw: Provider())
    monkeypatch.setattr(adapter.sys, "stdin", io.StringIO("Fix this"))
    monkeypatch.setenv("OMNI_EVAL_LOG_DIR", str(tmp_path / "runs"))
    assert asyncio.run(adapter.main()) == 0
    assert Path("new.txt").read_text() == "fix"
    assert len(list((tmp_path / "runs").glob("*/events.jsonl"))) == 1
    assert not (work / ".omniassistant").exists()
    assert closed == [True]
