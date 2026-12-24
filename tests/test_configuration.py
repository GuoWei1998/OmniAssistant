"""Configuration precedence, submit-time freezing and secret-free audit records."""

import asyncio
import json
from dataclasses import FrozenInstanceError, asdict

import pytest
from helpers import Approval, FakeProvider, response

from omniassistant.bootstrap import build_engine
from omniassistant.config import RUNTIME_ENV, Settings
from omniassistant.configuration import ConfigLayer, ConfigService
from omniassistant.contracts.requests import TaskIntent
from omniassistant.contracts.runs import RunConfig
from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.sessions.transcript import Session
from omniassistant.tools import coding_tools


@pytest.fixture
def clean_environment(monkeypatch):
    for key in [item[0] for item in RUNTIME_ENV.values()] + [
        "OMNIASSISTANT_API_KEY",
        "DEEPSEEK_API_KEY",
        "OMNIASSISTANT_BASE_URL",
        "OMNIASSISTANT_AGENT_ENV_URL",
        "OMNIASSISTANT_AGENT_ENV_TOKEN",
        "OMNIASSISTANT_PERMISSION_RULES",
    ]:
        monkeypatch.delenv(key, raising=False)


def test_settings_precedence_without_mutating_process_environment(
    tmp_path, monkeypatch, clean_environment
):
    path = tmp_path / "settings.env"
    path.write_text(
        "OMNIASSISTANT_MODEL=deepseek-v4-pro\nOMNIASSISTANT_MAX_STEPS=9\n"
        "OMNIASSISTANT_API_KEY=fixture-secret\nOMNIASSISTANT_AGENT_ENV_TOKEN=fixture-token\n"
    )
    monkeypatch.setenv("OMNIASSISTANT_MAX_STEPS", "11")
    settings = Settings.load(str(path))
    resolved = ConfigService.for_host(
        settings,
        host_defaults={"max_steps": 20},
        user={"max_steps": 13},
        request={"max_steps": 15},
        request_source="cli",
    )
    assert resolved.values.model == "deepseek-v4-pro"
    assert resolved.values.max_steps == 15
    assert dict(resolved.sources)["model"] == "dotenv"
    assert dict(resolved.sources)["max_steps"] == "cli"
    assert dict(ConfigService.for_host(settings).sources)["max_steps"] == "environment"
    serialized = json.dumps(resolved.snapshot())
    assert "fixture-secret" not in serialized and "fixture-token" not in serialized
    assert "api_key" not in serialized and "agent_env_token" not in serialized
    assert settings.api_key == "fixture-secret"
    import os

    assert "OMNIASSISTANT_MODEL" not in os.environ


def test_separate_dotenv_loads_do_not_leak_into_each_other(tmp_path, clean_environment):
    first, second = tmp_path / "first.env", tmp_path / "second.env"
    first.write_text("OMNIASSISTANT_MAX_STEPS=7\n")
    second.write_text("OMNIASSISTANT_MAX_STEPS=12\n")
    assert ConfigService.for_host(Settings.load(str(first))).values.max_steps == 7
    assert ConfigService.for_host(Settings.load(str(second))).values.max_steps == 12


def test_cli_default_and_explicit_values_have_different_sources(tmp_path, clean_environment):
    from omniassistant.entrypoints.cli import parser

    arguments = parser().parse_args([])
    assert arguments.max_steps is None
    settings = Settings.load(str(tmp_path / "missing"))
    defaults = ConfigService.for_host(settings, host_defaults={"max_steps": 20})
    assert defaults.values.max_steps == 20
    assert dict(defaults.sources)["max_steps"] == "host"
    explicit = ConfigService.for_host(settings, request={"max_steps": 20}, request_source="cli")
    assert dict(explicit.sources)["max_steps"] == "cli"


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_steps", 0),
        ("max_steps", True),
        ("thinking", "false"),
        ("context_window", -1),
        ("auto_compact", 1),
        ("model_timeout_s", float("nan")),
        ("model", None),
        ("retain_ratio", True),
    ],
)
def test_invalid_configuration_is_rejected_before_execution(field, value):
    with pytest.raises(ValueError):
        ConfigService.resolve(ConfigLayer("request", {field: value}))


def test_untrusted_fields_cannot_be_merged_or_echoed():
    for protected in ("api_key", "agent_env_token", "auto_approve", "permissions", "plan_mode"):
        with pytest.raises(ValueError) as raised:
            ConfigService.resolve(ConfigLayer("request", {protected: "fixture-secret"}))
        assert "fixture-secret" not in str(raised.value)


def test_submitted_snapshot_survives_later_settings_changes_and_is_journaled(tmp_path):
    host = {"max_steps": 2, "tool_timeout_s": 5}
    submitted = ConfigService.resolve(ConfigLayer("host", host))
    host["max_steps"] = 9
    host["tool_timeout_s"] = 99
    with pytest.raises(FrozenInstanceError):
        submitted.values.max_steps = 9
    serialized = submitted.snapshot()
    serialized["values"]["max_steps"] = 99
    assert submitted.values.max_steps == 2

    async def scenario():
        provider = FakeProvider(response(text="first"), response(text="second"))
        engine = build_engine(provider, coding_tools(), Approval())
        session = Session(tmp_path)
        result = await engine.submit(
            session, TaskIntent("first", submitted.values, configuration=submitted)
        )
        updated = ConfigService.resolve(ConfigLayer("host", host))
        second = await engine.submit(
            session, TaskIntent("second", updated.values, configuration=updated)
        )
        return result, second, session

    first, second, session = asyncio.run(scenario())
    for result, expected in ((first, 2), (second, 9)):
        start = json.loads(open(result.log_path).readline())
        assert start["data"]["configuration"]["values"]["max_steps"] == expected
        assert start["data"]["configuration"]["sources"]["max_steps"] == "host"
    rows = [
        json.loads(line)
        for line in (tmp_path / ".omniassistant/sessions" / (session.session_id + ".jsonl"))
        .read_text()
        .splitlines()
    ]
    starts = [row for row in rows if row["type"] == "started"]
    assert [row["configuration"]["values"]["max_steps"] for row in starts] == [2, 9]
    restored = JournalRepository(tmp_path / ".omniassistant/sessions").load(
        tmp_path, session.session_id
    )
    assert [message.content for message in restored.history] == [
        "first",
        "first",
        "second",
        "second",
    ]


def test_worker_uses_backend_snapshot_instead_of_worker_environment():
    frozen = ConfigService.resolve(ConfigLayer("environment", {"max_steps": 3, "thinking": True}))
    model = {
        "model_id": frozen.values.model,
        "default_limit": frozen.values.context_limit,
        "context_window": frozen.values.context_window,
        "runtime_config": frozen.snapshot(),
    }
    resolved = ConfigService.for_worker(
        model, Settings(api_key="fixture", thinking=False, run_overrides=(("max_steps", 999),))
    )
    assert resolved.values.max_steps == 3 and resolved.values.thinking
    assert resolved.snapshot() == frozen.snapshot()
    model["default_limit"] = 123
    with pytest.raises(ValueError, match="disagree"):
        ConfigService.for_worker(model, Settings(api_key="fixture"))


@pytest.mark.parametrize("mutation", ["missing", "secret", "version", "source"])
def test_corrupted_snapshot_never_falls_back_to_host_defaults(mutation):
    snapshot = ConfigService.resolve().snapshot()
    if mutation == "missing":
        snapshot["values"].pop("max_steps")
    elif mutation == "secret":
        snapshot["values"]["api_key"] = "fixture-secret"
    elif mutation == "version":
        snapshot["schema_version"] = 999
    else:
        snapshot["sources"]["max_steps"] = "untrusted-source"
    with pytest.raises(ValueError):
        ConfigService.for_worker({"runtime_config": snapshot}, Settings(api_key="fixture"))


def test_direct_runtime_call_records_caller_configuration(tmp_path):
    config = RunConfig(max_steps=4)
    engine = build_engine(FakeProvider(response(text="Done")), coding_tools(), Approval())
    result = asyncio.run(engine.submit(Session(tmp_path), TaskIntent("task", config)))
    start = json.loads(open(result.log_path).readline())["data"]
    assert start["configuration"]["values"] == asdict(config)
    assert set(start["configuration"]["sources"].values()) == {"caller"}


def test_cli_config_command_displays_effective_values_and_sources(
    tmp_path, monkeypatch, clean_environment, capsys
):
    from omniassistant.entrypoints.cli import parser, run_cli

    monkeypatch.setenv("OMNIASSISTANT_MAX_STEPS", "8")
    monkeypatch.setenv("OMNIASSISTANT_API_KEY", "fixture-secret")
    arguments = parser().parse_args(
        [
            "--workspace",
            str(tmp_path),
            "--env-file",
            str(tmp_path / "missing"),
            "--max-steps",
            "5",
            "/config",
        ]
    )
    assert asyncio.run(run_cli(arguments)) == 0
    displayed = json.loads(capsys.readouterr().err)
    assert displayed["values"]["max_steps"] == 5
    assert displayed["sources"]["max_steps"] == "cli"
    assert "api_key" not in displayed["values"]


def test_legacy_queued_run_keeps_its_model_and_marks_worker_time_choice():
    resolved = ConfigService.for_worker(
        {"model_id": "deepseek-flash", "context_window": 900000, "default_limit": 120000},
        Settings(api_key="fixture", thinking=True, run_overrides=(("max_steps", 999),)),
    )
    assert resolved.values.thinking
    assert resolved.values.max_steps == 80
    assert resolved.values.context_limit == 120000
    assert dict(resolved.sources)["thinking"] == "legacy_worker"


@pytest.mark.parametrize("snapshot", [None, [], {"schema_version": True}])
def test_malformed_snapshot_shape_is_rejected(snapshot):
    with pytest.raises(ValueError):
        ConfigService.restore(snapshot)
