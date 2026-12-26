"""Exercise handlers against real configuration, permissions, plans and journals."""

import asyncio
import json
from dataclasses import asdict, replace

import pytest
from helpers import Approval, FakeProvider
from test_plan_confirmation import setup_plan

from omniassistant.bootstrap import build_engine
from omniassistant.commands.builtins import BUILTIN_COMMANDS
from omniassistant.commands.handlers import CommandContext, handle_command
from omniassistant.commands.services import RuntimeCommandServices
from omniassistant.configuration.service import ConfigLayer, ConfigService
from omniassistant.contracts.commands import CommandArguments, CommandError, CommandRequest
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.errors import EventLogError
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.permissions.service import PermissionService
from omniassistant.sessions.service import SessionWrite
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def context_for(engine, session, mode="execute"):
    config = ConfigService.resolve(ConfigLayer("cli", {"max_steps": 12}))
    return CommandContext(session, config, RuntimeCommandServices(engine), mode, "local")


def run(text, context):
    return handle_command(BUILTIN_COMMANDS.parse(text), context)


def files(root):
    return {
        str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }


def test_queries_use_real_services_without_model_approval_or_persistence(tmp_path, capsys):
    provider, approval = FakeProvider(), Approval()
    permissions = PermissionService(host_rules=(PermissionRule("execute_command", "deny"),))
    engine = build_engine(
        provider,
        coding_tools(),
        approval,
        permissions=permissions,
        include_global_instructions=False,
    )
    session = Session(tmp_path)
    context = context_for(engine, session)
    before = files(tmp_path)
    results = {
        name: run(name, context)
        for name in (
            "/help",
            "/config",
            "/permissions",
            "/status",
            "/context",
        )
    }
    assert results["/config"].data["values"]["max_steps"] == 12
    assert results["/config"].data["sources"]["max_steps"] == "cli"
    assert results["/permissions"].data == permissions.snapshot(mode="execute")
    assert results["/status"].data["session_id"] == session.session_id
    assert results["/status"].data["configuration"] == context.configuration.snapshot()
    assert results["/status"].data["execution_environment"] == "local"
    assert results["/context"].data  # Actual context budget report, not a static placeholder.
    assert len(results["/help"].data["commands"]) == 14
    assert not provider.requests and not approval.requests
    assert not session.history and session.run_sequence == 0
    assert files(tmp_path) == before
    assert not capsys.readouterr().out and not capsys.readouterr().err
    json.dumps([asdict(result) for result in results.values()])
    permissions.replace_rules(host_rules=(PermissionRule("write_file", "deny"),))
    updated = run("/permissions", replace(context, mode="plan"))
    assert updated.data["revision"] == 1 and updated.data["mode"] == "plan"
    assert updated.data["rules"]["host"][0]["tool"] == "write_file"


def test_plan_queries_do_not_write_and_only_expose_reviewable_fields(tmp_path):
    engine, session, planned, provider, _ = setup_plan(tmp_path)
    context = context_for(engine, session, "plan")
    before, calls = files(tmp_path), len(provider.requests)
    for text in ("/plan", f"/plan {planned.plan.plan_id} 1"):
        result = run(text, context)
        assert set(result.data) == {
            "plan_id",
            "version",
            "status",
            "reason",
            "execution_run_id",
            "text",
        }
        assert result.data["text"] == engine.get_plan(session).text
        assert not result.mode_changed
    status = run("/status", context)
    assert "text" not in status.data["plan"] and "inputs" not in status.data["plan"]
    assert files(tmp_path) == before and len(provider.requests) == calls
    # An explicit plan reference must remain a query even in execute mode.
    result = run(f"/plan {planned.plan.plan_id} 1", replace(context, mode="execute"))
    assert not result.mode_changed and files(tmp_path) == before


def test_plan_controls_persist_without_creating_a_run(tmp_path):
    provider = FakeProvider()
    engine = build_engine(provider, coding_tools(), Approval(), include_global_instructions=False)
    session = Session(tmp_path)
    context = context_for(engine, session)
    entered = run("/plan", context)
    assert entered.mode_changed and entered.data["mode"] == "plan"
    context = replace(context, mode="plan")
    before = files(tmp_path)
    empty = run("/plan", context)
    assert "No plan yet" in empty.message and not empty.mode_changed
    assert files(tmp_path) == before
    exited = run("/exit-plan", context)
    assert exited.mode_changed and exited.data["mode"] == "execute"
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert restored.control_state.mode == "execute" and restored.run_sequence == 0
    assert not provider.requests


def test_revise_and_reject_use_versioned_plan_service_and_journal(tmp_path):
    engine, session, planned, provider, _ = setup_plan(tmp_path)
    context = context_for(engine, session, "plan")
    calls = len(provider.requests)
    plan_id = planned.plan.plan_id
    revised = run(f"/revise-plan {plan_id} 1 new  plan\nnext step", context)
    assert revised.data["version"] == 2 and revised.data["text"] == "new  plan\nnext step"
    with pytest.raises(CommandError) as caught:
        run(f"/reject-plan {plan_id} 1", context)
    assert caught.value.code == "unavailable_state"
    assert caught.value.result.reason == "plan_stale"
    rejected = run(f"/reject-plan {plan_id} 2", context)
    assert rejected.data["status"] == "rejected"
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert engine.get_plan(restored).status == "rejected"
    assert engine.get_plan(restored).version == 2
    assert len(provider.requests) == calls and restored.run_sequence == 1


def test_exit_plan_invalidates_grant_without_execution(tmp_path):
    engine, session, _, provider, approval = setup_plan(tmp_path)
    calls = len(provider.requests)
    result = run("/exit-plan", context_for(engine, session, "plan"))
    assert result.mode_changed
    plan = engine.get_plan(session)
    assert plan.status == "invalidated" and plan.reason == "user_exited_plan"
    assert plan.execution_run_id is None and session.run_sequence == 1
    assert len(provider.requests) == calls and not approval.requests


@pytest.mark.parametrize("change", ["unusable", "interrupted", "running"])
def test_controls_respect_existing_session_and_busy_checks(tmp_path, change):
    engine = build_engine(FakeProvider(), coding_tools(), Approval())
    session = Session(tmp_path)
    if change == "running":
        engine.state.dispatch({"type": "run.started", "run_id": "active"})
    elif change == "unusable":
        session.usable = False
    else:
        session.interrupted = True
    with pytest.raises(CommandError) as caught:
        run("/plan", context_for(engine, session))
    assert caught.value.code == "unavailable_state"
    assert not session.control_state
    assert not files(tmp_path)


def test_typed_calls_cannot_bypass_host_or_argument_checks(tmp_path):
    engine = build_engine(FakeProvider(), coding_tools(), Approval())
    context = context_for(engine, Session(tmp_path))
    for name, args, changes, code in (
        ("/plan", CommandArguments(), {"host": "web"}, "unsupported_host"),
        ("/unknown", CommandArguments(), {}, "unknown_command"),
        ("/status", CommandArguments(text="extra"), {}, "invalid_arguments"),
        ("/revise-plan", CommandArguments(), {}, "invalid_arguments"),
        ("/compact", CommandArguments(), {}, "unavailable_state"),
    ):
        with pytest.raises(CommandError) as caught:
            handle_command(CommandRequest(name, args), replace(context, **changes))
        assert caught.value.code == code
    assert not files(tmp_path)


def test_plan_errors_keep_reason_and_log_failure_propagates(tmp_path, monkeypatch):
    engine = build_engine(FakeProvider(), coding_tools(), Approval())
    context = context_for(engine, Session(tmp_path), "plan")
    with pytest.raises(CommandError) as caught:
        run("/plan missing 1", context)
    assert caught.value.result.reason == "plan_not_found"

    def fail(*args):
        raise EventLogError("disk failure")

    monkeypatch.setattr(SessionWrite, "change_mode", fail)
    with pytest.raises(EventLogError):
        run("/exit-plan", context)
    assert not context.session.usable


@pytest.mark.parametrize(
    "command", ["/config", "/permissions", "/status", "/context", "/help", "/plan"]
)
def test_cli_json_uses_handler_result_without_model(tmp_path, monkeypatch, capsys, command):
    from omniassistant.entrypoints import cli

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider()
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: provider)
    monkeypatch.setenv("OMNIASSISTANT_API_KEY", "fixture")
    args = cli.parser().parse_args(
        [
            command,
            "--workspace",
            str(tmp_path),
            "--execution",
            "local",
            "--json",
            "--env-file",
            str(tmp_path / "missing"),
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.err)
    assert result["command"] == command and result["kind"] == "data"
    assert not captured.out and not provider.requests


def test_cli_json_error_retains_service_reason(tmp_path, monkeypatch, capsys):
    from omniassistant.entrypoints import cli

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *a, **kw: Provider())
    monkeypatch.setenv("OMNIASSISTANT_API_KEY", "fixture")
    args = cli.parser().parse_args(
        [
            "/plan missing 1",
            "--workspace",
            str(tmp_path),
            "--execution",
            "local",
            "--json",
            "--env-file",
            str(tmp_path / "missing"),
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 1
    result = json.loads(capsys.readouterr().err)
    assert result["kind"] == "error" and result["reason"] == "plan_not_found"
