import asyncio
import json
from dataclasses import replace

import pytest
from helpers import Approval, FakeProvider, call, response

from omniassistant.bootstrap import build_engine
from omniassistant.context import ContextManager
from omniassistant.context.compaction import HEADINGS
from omniassistant.context.instructions import load_instructions
from omniassistant.contracts.messages import Message, Usage
from omniassistant.contracts.requests import CompactIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.errors import ModelError
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.sessions.service import INTERRUPTED, SessionWrite
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools
from omniassistant.tools.protocol import ToolResult


def summary():
    text = "\n".join(f"## {heading}\n事实" for heading in HEADINGS)
    return replace(response(text=text), usage=Usage(500, 100, 250))


def old_batch():
    action = Message(
        "assistant",
        tool_calls=(call("read_file", {"path": "src.py"}, "old"),),
        provider_state={"reasoning_content": "read first"},
    )
    observation = ToolResult("old", "ok", {"text": "a" * 15000}).message()
    return [action, observation]


def runtime(provider):
    return build_engine(provider, coding_tools(), Approval(), include_global_instructions=False)


def run(coro):
    return asyncio.run(coro)


def store(path):
    return JournalRepository(path / ".omniassistant/sessions")


def test_prune_then_compact_and_replay(tmp_path):
    # Retain the latest entire multi-call batch, even with a boundary inside it.
    latest = Message(
        "assistant", tool_calls=(call("read_file", {}, "a"), call("read_file", {}, "b"))
    )
    tail = [
        latest,
        ToolResult("a", "ok", {"text": "a" * 3000}).message(),
        ToolResult("b", "ok", {"text": "b" * 3000}).message(),
    ]
    user = Message("user", "保持已有签名不变")
    initial = [user, *old_batch(), Message("assistant", "x" * 21000), *tail]
    session = Session(tmp_path, history=initial)
    provider = FakeProvider(summary(), replace(response(text="done"), usage=Usage(2000, 2, 500)))
    result = run(
        runtime(provider).submit(
            session,
            TaskIntent(
                "继续验证",
                RunConfig(
                    max_steps=1,
                    context_limit=15000,
                    max_output_tokens=500,
                    compact_threshold=0.65,
                    retain_ratio=0.1,
                ),
            ),
        )
    )
    assert result.status == "completed" and result.steps == 1
    assert result.usage == Usage(2500, 102, 750)
    summary_request, normal = provider.requests
    assert summary_request.messages[2] == initial[1]
    old = summary_request.messages[3]
    assert old.tool_call_id == "old" and json.loads(old.content)["cleared"]
    assert normal.messages[1].content.startswith("[会话摘要]")
    assert user.content in normal.messages[1].content
    assert list(normal.messages[2:-1]) == tail
    journal = store(tmp_path)
    assert journal.load(tmp_path, "last").history == session.history
    raw = journal.path(session.session_id).read_text()
    assert "a" * 15000 in raw
    assert '"type": "prune"' in raw and '"type": "compact"' in raw
    report = ContextManager(tmp_path, 15000, session=session).report(
        session.history, coding_tools().schemas(), RunConfig()
    )
    assert report["total"] > 2000 and report["cache_hit_rate"] == 0.25


def test_pruning_alone_skips_summary(tmp_path):
    batch = old_batch()
    session = Session(tmp_path, history=[*batch, Message("assistant", "x" * 1500)])
    provider = FakeProvider(response(text="ok"))
    config = RunConfig(
        context_limit=8000, max_output_tokens=500, retain_ratio=0.04, compact_threshold=0.6
    )
    assert (
        run(runtime(provider).submit(session, TaskIntent("continue", config))).status == "completed"
    )
    assert len(provider.requests) == 1
    assert session.history[0] == batch[0]
    assert json.loads(session.history[1].content)["cleared"]


@pytest.mark.parametrize(
    "invalid",
    [
        response(text="wrong format"),
        response(text="x", finish="length"),
        response(call("write_file", {"path": "bad", "content": "x"})),
        ModelError("model_timeout", "timeout"),
    ],
)
def test_failed_summary_falls_back_only_under_hard_limit(tmp_path, invalid):
    for size, expected in [(10000, "completed"), (16100, "limited")]:
        session = Session(
            tmp_path, history=[Message("assistant", "x" * size), Message("assistant", "y" * 2500)]
        )
        provider = FakeProvider(invalid, response(text="OK"))
        result = run(
            runtime(provider).submit(
                session,
                TaskIntent(
                    "task",
                    RunConfig(
                        context_limit=8000,
                        max_output_tokens=1000,
                        retain_ratio=0.05,
                        compact_threshold=0.6,
                    ),
                ),
            )
        )
        assert result.status == expected
        assert session.history[0].content == "x" * size
        assert not (tmp_path / "bad").exists()


def test_provider_overflow_only_retries_once(tmp_path):
    session = Session(
        tmp_path, history=[Message("user", "constraint"), Message("assistant", "history" * 900)]
    )
    overflow = ModelError("context_budget", "over window")
    provider = FakeProvider(overflow, summary(), overflow)
    result = run(runtime(provider).submit(session, TaskIntent("new task", RunConfig())))
    assert result.stop_reason == "context_budget" and result.steps == 1
    assert len(provider.requests) == 3
    assert provider.requests[-1].messages[-1].content == "new task"


def test_repeated_manual_compaction_keeps_original_words(tmp_path):
    session = Session(
        tmp_path, history=[Message("user", "exact words"), Message("assistant", "ok")]
    )
    provider = FakeProvider(summary(), response(text="done"), summary())
    agent = runtime(provider)
    config = RunConfig()
    for action in ("compact", "task", "compact"):
        if action == "compact":
            result = run(agent.compact(session, CompactIntent("tests", config)))
            assert result.steps == 0
            assert provider.requests[-1].messages[-1].content.endswith("tests")
        else:
            result = run(agent.submit(session, TaskIntent("new constraint", config)))
        assert result.status == "completed"
    assert session.history[0].provider_state["originals"] == "exact words\n\nnew constraint"
    assert sum("originals" in m.provider_state for m in session.history) == 1


def test_instruction_scope_and_run_lifetime(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    global_file = tmp_path / "home/.omniassistant/AGENTS.md"
    global_file.parent.mkdir(parents=True)
    global_file.write_text("global instruction")
    project = tmp_path / "AGENTS.md"
    project.write_text("project convention")
    text = load_instructions(tmp_path)
    assert text.index("global instruction") < text.index("project convention")
    session = Session(tmp_path)
    agent = runtime(FakeProvider(response(text="one"), response(text="two")))
    run(agent.submit(session, TaskIntent("first", RunConfig())))
    project.write_text("updated instruction")
    run(agent.submit(session, TaskIntent("second", RunConfig())))
    assert "updated instruction" in agent.provider.requests[-1].messages[0].content
    assert "project convention" in agent.provider.requests[0].messages[0].content
    restored = store(tmp_path).load(tmp_path, "last")
    agent.context(restored, RunConfig(), "local")
    assert "updated instruction" in restored.instructions
    project.write_text("大" * 14000)
    text = load_instructions(tmp_path)
    assert "global instruction" not in text and "truncated" in text


def test_torn_journal_resume_warns_and_never_executes_incomplete_batch(tmp_path):
    session = Session(tmp_path)
    journal = store(tmp_path)
    writer = SessionWrite(journal, session)
    writer.start("aborted", session.model, "original")
    writer.close()
    with journal.path(session.session_id).open("ab") as stream:
        stream.write(b'{"type":"messages","messages":[{"role":"assistant"')
    restored = journal.load(tmp_path, "last")
    assert restored.interrupted
    provider = FakeProvider(response(text="checked"))
    run(runtime(provider).submit(restored, TaskIntent("inspect", RunConfig())))
    assert [m.content for m in provider.requests[0].messages[1:]] == [
        "original",
        INTERRUPTED,
        "inspect",
    ]
    restored_again = journal.load(tmp_path, session.session_id)
    assert not restored_again.interrupted and restored_again.history == restored.history


@pytest.mark.parametrize(
    "stop_at,written,committed",
    [("tool.started", False, False), ("tool.finished", True, False), ("step.finished", True, True)],
)
def test_resume_after_process_death(tmp_path, stop_at, written, committed):
    import subprocess
    import sys
    from pathlib import Path

    program = """
import asyncio, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from helpers import Approval, FakeProvider, call, response
from omniassistant.contracts.runs import RunConfig
from omniassistant.sessions.transcript import Session
from omniassistant.bootstrap import build_engine
from omniassistant.tools import coding_tools

def observe(event):
    if event["type"] == sys.argv[2]:
        os._exit(47)

batch = response(call("write_file", {"path": "effect", "content": "done"}, "write"),
                 call("read_file", {"path": "effect"}, "read"))
from omniassistant.contracts.requests import TaskIntent
agent = build_engine(FakeProvider(batch), coding_tools(), Approval(), observer=observe,
                     include_global_instructions=False)
asyncio.run(agent.submit(Session(Path(sys.argv[1])), TaskIntent("do work", RunConfig())))
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path), stop_at, str(Path(__file__).parent)],
        timeout=10,
    )
    assert result.returncode == 47
    assert (tmp_path / "effect").exists() == written
    session = store(tmp_path).load(tmp_path, "last")
    assert session.interrupted
    assert [m.tool_call_id for m in session.history if m.role == "tool"] == (
        ["write", "read"] if committed else []
    )
    provider = FakeProvider(response(text="workspace inspected"))
    agent = runtime(provider)
    assert (
        run(agent.submit(session, TaskIntent("inspect state", RunConfig()))).status == "completed"
    )
    assert not agent.approval.requests
    assert (tmp_path / "effect").exists() == written


def test_interactive_context_commands_and_resume(tmp_path, monkeypatch, capsys):
    from omniassistant.entrypoints import cli

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(response(text="first answer"), summary(), response(text="second answer"))
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *args, **kwargs: provider)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    commands = iter(["one", "/context", "/compact remember paths", "/new", "two", "/exit"])

    async def read_line(_):
        return next(commands)

    monkeypatch.setattr(cli, "read_line", read_line)
    options = ["--workspace", str(tmp_path), "--env-file", str(tmp_path / "no-env")]
    assert cli.main(options) == 0
    assert '"cache_hit_rate"' in capsys.readouterr().err
    assert provider.requests[1].messages[-1].content.endswith("remember paths")
    assert [m.content for m in provider.requests[2].messages[1:]] == ["two"]
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: Provider(response(text="done")))
    assert cli.main([*options, "--resume", "last", "three"]) == 0
    assert [m.content for m in store(tmp_path).load(tmp_path, "last").history] == [
        "two",
        "second answer",
        "three",
        "done",
    ]


def test_active_and_stale_sessions_cannot_overwrite_newer_history(tmp_path):
    active = Session(tmp_path)
    agent = runtime(FakeProvider(response(text="first"), response(text="second")))
    run(agent.submit(active, TaskIntent("one", RunConfig())))
    journal = store(tmp_path)
    stale = journal.load(tmp_path, "last")
    with journal.acquire(active), pytest.raises(ValueError, match="another process"):
        journal.load(tmp_path, "last")
    run(agent.submit(active, TaskIntent("two", RunConfig())))
    result = run(agent.submit(stale, TaskIntent("stale", RunConfig())))
    assert result.stop_reason == "log_error"
    assert journal.load(tmp_path, "last").history == active.history
