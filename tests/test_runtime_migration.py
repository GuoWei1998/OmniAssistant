import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import Approval, FakeProvider, response

from omniassistant.bootstrap import build_engine
from omniassistant.commands.dispatcher import dispatch
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.infrastructure.transport.worker_protocol import load_receipt
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


def test_offline_copy_restores_legacy_session_and_receipt(tmp_path):
    source = tmp_path / "legacy"
    destination = tmp_path / "upgraded"
    (source / "sessions").mkdir(parents=True)
    journal = source / "sessions" / "session.jsonl"
    started = {"type": "started", "model": "deepseek-flash", "messages": []}
    original = json.dumps(started) + "\n"
    journal.write_text(original)
    receipt = source / "runs/run/receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"attempt_id": "attempt", "result": {"status": "completed"}}))
    with pytest.raises(ValueError, match="offline migration"):
        JournalRepository(source / "sessions").load(tmp_path, "session")

    script = Path(__file__).resolve().parents[1] / "deploy/migrate_runtime.py"
    subprocess.run([sys.executable, str(script), str(source), str(destination)], check=True)

    session = JournalRepository(destination / "sessions").load(tmp_path, "session")
    assert session.interrupted and session.model == "deepseek-flash"
    assert load_receipt(destination / "runs/run/receipt.json")["result"]["status"] == "completed"
    assert journal.read_text() == original


def test_state_subscription_can_cancel_active_run(tmp_path):
    engine = build_engine(FakeProvider(response(text="unused")), coding_tools(), Approval())
    seen = []

    def on_change(view):
        seen.append(view.status)
        if view.step == 1 and view.status == "running":
            assert engine.cancel(view.run_id)

    unsubscribe = engine.state.subscribe(on_change)
    result = asyncio.run(engine.submit(Session(tmp_path), TaskIntent("task", RunConfig())))
    unsubscribe()
    assert result.status == "cancelled"
    assert seen == ["running", "running", "cancelled"]
    assert engine.state.select(lambda view: view.status) == "cancelled"


def test_unknown_slash_command_is_rejected_at_input_boundary():
    with pytest.raises(ValueError, match="Unknown command"):
        dispatch("/missing", RunConfig())


def test_runtime_and_contracts_do_not_import_host_or_infrastructure():
    import ast

    root = Path(__file__).resolve().parents[1] / "src/omniassistant"
    forbidden = ("entrypoints", "infrastructure", "worker", "bootstrap", "services.api.deepseek")
    for package in ("runtime", "contracts"):
        for path in (root / package).glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                elif isinstance(node, ast.Import):
                    modules = [entry.name for entry in node.names]
                else:
                    continue
                for module in modules:
                    assert not any(
                        module.startswith(f"omniassistant.{prefix}") for prefix in forbidden
                    ), f"{path.name} depends on {module}"
