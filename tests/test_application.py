"""Application routing and CLI host behavior without live model or sandbox services."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import Approval, FakeProvider, response
from test_plan_confirmation import setup_plan, write_result

from omniassistant.application import Application, execute
from omniassistant.bootstrap import build_engine
from omniassistant.configuration.service import ConfigLayer, ConfigService
from omniassistant.contracts.commands import (
    CommandArguments,
    CommandData,
    CommandError,
    CommandRequest,
    HostActionResult,
)
from omniassistant.contracts.requests import CompactIntent, ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunResult
from omniassistant.entrypoints import cli
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def application(tmp_path, *responses, mode=None, host="cli", prepare=None):
    provider = FakeProvider(*responses)
    engine = build_engine(provider, coding_tools(), Approval(), include_global_instructions=False)
    config = ConfigService.resolve(ConfigLayer("cli", {"max_steps": 12}))
    return (
        Application(
            engine, config, "local", initial_mode=mode, host=host, prepare_execution=prepare
        ),
        Session(tmp_path),
        provider,
    )


def test_queries_and_host_actions_do_not_prepare_or_execute_a_model(tmp_path):
    prepared = []
    app, session, provider = application(tmp_path, prepare=lambda: prepared.append(True))

    async def scenario():
        for text in ("/help", "/config", "/permissions", "/context", "/status"):
            assert isinstance(await app.handle(session, text), CommandData)
        for text, action, selector in (
            ("/new", "new", None),
            ("/resume", "resume", None),
            ("/resume abc", "resume", "abc"),
            ("/exit", "exit", None),
        ):
            result = await app.handle(session, text)
            assert result == HostActionResult(text.split()[0], action, selector)
        # The application returns actions; it does not replace the host's session.
        assert session.run_sequence == 0 and not session.history

    asyncio.run(scenario())
    assert not prepared and not provider.requests
    assert not list(tmp_path.iterdir())


def test_task_route_injects_snapshot_mode_and_resets_startup_override(tmp_path):
    prepared = []
    app, session, provider = application(
        tmp_path,
        response(text="read-only plan"),
        mode="plan",
        prepare=lambda: prepared.append(True),
    )
    result = asyncio.run(app.handle(session, "Analyze only"))
    assert isinstance(result, RunResult) and result.status == "completed"
    assert prepared == [True] and len(provider.requests) == 1
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert restored.last_mode == "plan"
    assert app.mode(Session(tmp_path)) == "execute"
    events = [json.loads(line) for line in Path(result.log_path).read_text().splitlines()]
    started = next(event for event in events if event["type"] == "run.started")
    assert started["data"]["configuration"] == app.configuration.snapshot()


def test_compact_routes_to_special_entry_with_focus_and_snapshot(tmp_path, monkeypatch):
    app, session, provider = application(tmp_path)
    seen = []

    async def compact(current, intent):
        seen.append((current, intent))
        return "compacted"

    async def forbidden(*args):
        raise AssertionError("Must not start ordinary loop")

    monkeypatch.setattr(app.engine, "compact", compact)
    monkeypatch.setattr(app.engine, "submit", forbidden)
    assert asyncio.run(app.handle(session, "/compact retain  file names")) == "compacted"
    assert seen[0][0] is session
    intent = seen[0][1]
    assert isinstance(intent, CompactIntent) and intent.focus == "retain  file names"
    assert intent.configuration is app.configuration
    assert not provider.requests


def test_exact_plan_confirmation_uses_existing_validation(tmp_path):
    engine, session, planned, provider, _ = setup_plan(tmp_path)
    app = Application(engine, ConfigService.resolve(), "local")
    before = len(provider.requests)
    # Input changed: route must retain the real dependency checks, not call submit instead.
    (tmp_path / "input.txt").write_text("changed")
    result = asyncio.run(app.handle(session, f"/approve-plan {planned.plan.plan_id} 1"))
    assert result.status == "failed" and result.stop_reason == "plan_stale"
    assert "input_file_changed" in result.error
    assert len(provider.requests) == before


def test_confirm_route_runs_exact_plan_with_original_tool_approval(tmp_path):
    engine, session, planned, provider, approval = setup_plan(
        tmp_path, write_result(), response(text="done")
    )
    app = Application(engine, ConfigService.resolve(), "local")
    request = CommandRequest(
        "/approve-plan", CommandArguments(plan_id=planned.plan.plan_id, version=1)
    )
    result = asyncio.run(app.handle(session, request))
    assert result.status == "completed" and result.run_id != planned.run_id
    assert result.plan == planned.plan and len(approval.requests) == 1
    assert (tmp_path / "result.txt").read_text() == "verified"
    assert len(provider.requests) == 4


def test_mode_changes_and_session_reset_are_owned_by_application(tmp_path):
    app, session, _ = application(tmp_path, mode="plan")

    async def scenario():
        assert app.mode(session) == "plan"
        await app.handle(session, "/exit-plan")
        assert app.mode(session) == "execute"
        app.reset_session()
        assert app.mode(Session(tmp_path)) == "plan"
        await app.handle(session, "/plan")  # In startup Plan mode: view, not execute.
        assert session.run_sequence == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "value,host,code",
    [
        ("/missing", "cli", "unknown_command"),
        ("/plan", "web", "unsupported_host"),
        ("/approve-plan id 0", "cli", "invalid_arguments"),
        (CommandRequest("/new", CommandArguments(text="extra")), "cli", "invalid_arguments"),
        ("  ", "cli", "invalid_arguments"),
    ],
)
def test_invalid_input_never_reaches_execution_preparation(tmp_path, value, host, code):
    def forbidden():
        raise AssertionError("Must not prepare model")

    app, session, provider = application(tmp_path, host=host, prepare=forbidden)
    with pytest.raises(CommandError) as caught:
        asyncio.run(app.handle(session, value))
    assert caught.value.code == code and not provider.requests


def test_typed_execute_keeps_host_intent_configuration_and_mode(tmp_path, monkeypatch):
    app, session, _ = application(tmp_path)
    calls = []

    async def record(current, intent):
        calls.append((current, intent))
        return "result"

    for method in ("submit", "compact", "confirm_plan"):
        monkeypatch.setattr(app.engine, method, record)
    from omniassistant.contracts.plans import PlanRef

    intents = (
        TaskIntent("/plan is ordinary task text", app.configuration.values, mode="execute"),
        CompactIntent("focus", app.configuration.values),
        ConfirmPlanIntent(PlanRef("abc", 2), app.configuration.values),
    )
    for intent in intents:
        assert asyncio.run(execute(app.engine, session, intent)) == "result"
        assert calls[-1] == (session, intent)
    with pytest.raises(TypeError, match="Unsupported"):
        asyncio.run(execute(app.engine, session, object()))


@pytest.mark.parametrize(
    "command",
    [
        "/help",
        "/config",
        "/permissions",
        "/status",
        "/context",
        "/plan",
        "/exit-plan",
        "/new",
        "/exit",
        "/missing",
    ],
)
def test_cli_local_commands_do_not_construct_provider(tmp_path, monkeypatch, capsys, command):
    def forbidden(*args, **kwargs):
        raise AssertionError("Local command must not construct a credentialed provider")

    monkeypatch.setattr(cli, "DeepSeekProvider", forbidden)
    args = cli.parser().parse_args(
        [
            command,
            "--execution",
            "local",
            "--workspace",
            str(tmp_path),
            "--json",
            "--env-file",
            str(tmp_path / "missing"),
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == (1 if command == "/missing" else 0)
    result = json.loads(capsys.readouterr().err)
    assert result["command"] == command


def test_cli_bootstrap_reuses_and_closes_one_provider(tmp_path, monkeypatch, capsys):
    class Provider(FakeProvider):
        closed = 0

        async def aclose(self):
            self.closed += 1

    provider = Provider(response(text="first"), response(text="second"))
    created = []

    def create(*args, **kwargs):
        created.append(True)
        return provider

    monkeypatch.setattr(cli, "DeepSeekProvider", create)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    inputs = iter(["one", "/new", "two", "/exit"])

    async def read_line(prompt):
        return next(inputs)

    monkeypatch.setattr(cli, "read_line", read_line)
    args = cli.parser().parse_args(
        [
            "--execution",
            "local",
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 0
    assert created == [True] and provider.closed == 1 and len(provider.requests) == 2
    assert provider.requests[1].messages[-1].content == "two"
    capsys.readouterr()


def test_cli_resume_failure_is_structured_without_constructing_model(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "DeepSeekProvider", lambda *a, **k: pytest.fail("Must not create provider")
    )
    args = cli.parser().parse_args(
        [
            "/resume missing",
            "--execution",
            "local",
            "--workspace",
            str(tmp_path),
            "--json",
            "--env-file",
            str(tmp_path / "missing"),
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 1
    result = json.loads(capsys.readouterr().err)
    assert result["reason"] == "session_restore_failed"


def test_local_query_works_in_process_without_credentials(tmp_path):
    import os

    env = os.environ.copy()
    env.pop("OMNIASSISTANT_API_KEY", None)
    env.pop("DEEPSEEK_API_KEY", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "omniassistant",
            "/config",
            "--execution",
            "local",
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stderr)["kind"] == "data" and not result.stdout


def test_cli_host_resume_replaces_session_and_preserves_history(tmp_path, monkeypatch, capsys):
    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider(response(text="first answer"), response(text="second answer"))
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **k: provider)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    commands = iter(["one", "/new", "/resume last", "two", "/exit"])

    async def read_line(prompt):
        return next(commands)

    monkeypatch.setattr(cli, "read_line", read_line)
    args = cli.parser().parse_args(
        [
            "--execution",
            "local",
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 0
    assert [message.content for message in provider.requests[1].messages[1:]] == [
        "one",
        "first answer",
        "two",
    ]
    capsys.readouterr()
