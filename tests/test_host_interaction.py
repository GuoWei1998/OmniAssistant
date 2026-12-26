"""Host state is visible after resume and cancellation without granting new authority."""

import asyncio
import json

from helpers import FakeProvider, call, response
from test_plan_confirmation import setup_plan

from omniassistant.contracts.requests import ConfirmPlanIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.infrastructure.persistence.journal import JournalRepository


def test_cli_status_restores_last_mode_and_shows_next_configuration(tmp_path, monkeypatch, capsys):
    from omniassistant.entrypoints import cli

    _, session, planned, _, _ = setup_plan(tmp_path)

    class Provider(FakeProvider):
        async def aclose(self):
            pass

    provider = Provider()
    monkeypatch.setattr(cli, "DeepSeekProvider", lambda *args, **kwargs: provider)
    monkeypatch.setenv("OMNIASSISTANT_API_KEY", "fixture-secret")
    args = cli.parser().parse_args(
        [
            "--execution",
            "local",
            "--workspace",
            str(tmp_path),
            "--resume",
            session.session_id,
            "--env-file",
            str(tmp_path / "missing"),
            "/status",
        ]
    )
    assert asyncio.run(cli.run_cli(args)) == 0
    status = json.loads(capsys.readouterr().err)
    assert status["last_run_mode"] == "plan" and status["next_mode"] == "execute"
    assert status["execution_environment"] == "local"
    assert status["plan"]["plan_id"] == planned.plan.plan_id
    assert status["plan"]["status"] == "pending"
    assert status["configuration"]["values"]["max_steps"] == 20
    assert "fixture-secret" not in str(status) and not provider.requests


def test_cancelled_confirmed_run_is_persisted_as_invalidated(tmp_path):
    engine, session, planned, _, _ = setup_plan(
        tmp_path,
        response(call("write_file", {"path": "new.txt", "content": "never written"})),
    )

    async def scenario():
        waiting = asyncio.Event()

        class Waiting:
            async def approve(self, request):
                waiting.set()
                await asyncio.Event().wait()
                return True

        engine.approval = Waiting()
        task = asyncio.create_task(
            engine.confirm_plan(session, ConfirmPlanIntent(planned.plan, RunConfig()))
        )
        await waiting.wait()
        task.cancel()
        result = await task
        assert result.status == "cancelled" and result.plan_status == "invalidated"
        assert engine.get_plan(session).reason == "execution_cancelled"

    asyncio.run(scenario())
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    plan = engine.get_plan(restored)
    assert plan.status == "invalidated" and plan.execution_run_id
    assert not (tmp_path / "new.txt").exists()


def test_plan_display_omits_private_dependencies(tmp_path, capsys):
    from dataclasses import replace

    from omniassistant.entrypoints.cli import show_plan

    engine, session, _, _, _ = setup_plan(tmp_path)
    plan = replace(
        engine.get_plan(session), status="invalidated", reason="input_listing_incomplete"
    )
    show_plan(plan)
    output = capsys.readouterr().err
    assert plan.text in output and plan.plan_id in output and "文件列表不完整" in output
    assert "context_digest" not in output and "input.txt" not in output
    assert plan.inputs.workspace not in output
    show_plan(plan, as_json=True)
    visible = json.loads(capsys.readouterr().err)
    assert visible["text"] == plan.text
    assert set(visible) == {"plan_id", "version", "status", "reason", "text", "execution_run_id"}
