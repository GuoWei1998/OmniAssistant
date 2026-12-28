"""Command boundary tests require neither model credentials nor a runtime instance."""

import json
from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from omniassistant.commands.builtins import BUILTIN_COMMANDS
from omniassistant.commands.dispatcher import COMMANDS, CommandAction, dispatch
from omniassistant.commands.registry import CommandRegistry, CommandSpec, ParameterSpec
from omniassistant.contracts.commands import (
    CommandArguments,
    CommandData,
    CommandError,
    HostActionResult,
)
from omniassistant.contracts.plans import PlanRef
from omniassistant.contracts.requests import CompactIntent, ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig


def test_registration_checks_duplicates_and_freezes_definitions():
    registry = CommandRegistry()
    spec = CommandSpec("/test", "Test command", "/test", "query")
    registry.register(spec)
    with pytest.raises(ValueError, match="Duplicate"):
        registry.register(spec)
    registry.freeze()
    with pytest.raises(ValueError, match="frozen"):
        registry.register(replace(spec, name="/other", usage="/other"))
    with pytest.raises(FrozenInstanceError):
        spec.description = "changed"
    assert registry.specs() == (spec,)


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "not-a-command"},
        {"description": " "},
        {"kind": "tool"},
        {"arities": (1,)},
        {"arities": (True,)},
        {"hosts": ()},
        {"hosts": ("unknown",)},
        {"parameters": (ParameterSpec("plan_id"),)},
        {"parameters": (ParameterSpec("version"),)},
        {"parameters": (ParameterSpec("text", remainder=True), ParameterSpec("selector"))},
        {"parameters": (ParameterSpec("text"), ParameterSpec("text"))},
    ],
)
def test_invalid_definitions_are_rejected(changes):
    with pytest.raises(ValueError, match="specification"):
        replace(CommandSpec("/test", "Test command", "/test", "query"), **changes)


@pytest.mark.parametrize(
    "text",
    [
        "/status extra",
        "/help extra",
        "/exit-plan execute",
        "/resume id extra",
        "/plan id",
        "/plan id 1 extra",
        "/reject-plan",
        "/reject-plan id 2 extra",
        "/revise-plan id 1",
        "/approve-plan id",
        "/approve-plan id 2 extra",
    ],
)
def test_invalid_argument_counts_have_public_code_and_usage(text):
    with pytest.raises(CommandError) as caught:
        dispatch(text, RunConfig())
    failure = caught.value.result
    assert failure.code == "invalid_arguments"
    assert failure.command == text.split()[0]
    assert failure.usage.startswith(failure.command)


@pytest.mark.parametrize("version", ["0", "-1", "1.5", "True", "+1", "1_0", "x", "9" * 5000])
def test_invalid_versions_are_classified(version):
    with pytest.raises(CommandError) as caught:
        dispatch(f"/approve-plan id {version}", RunConfig())
    assert caught.value.code == "invalid_arguments"


def test_plan_references_and_free_text_are_parsed_once_without_losing_content():
    command = BUILTIN_COMMANDS.parse('/revise-plan abc 2 第一行  保留空格\n第二行 "原样"')
    assert command.arguments.plan == PlanRef("abc", 2)
    assert command.arguments.text == '第一行  保留空格\n第二行 "原样"'
    assert BUILTIN_COMMANDS.parse("/plan").arguments.plan is None
    assert BUILTIN_COMMANDS.parse("/plan abc 2").arguments.plan == PlanRef("abc", 2)
    assert BUILTIN_COMMANDS.parse("/resume last").arguments.selector == "last"
    assert BUILTIN_COMMANDS.parse("/resume").arguments.selector is None
    assert dispatch("/compact  保留  重点\n与限制", RunConfig()).focus == "保留  重点\n与限制"
    assert dispatch("/compact", RunConfig()).focus == ""


def test_dispatch_preserves_existing_inputs_and_exposes_typed_arguments():
    config = RunConfig()
    task = dispatch("解释 /plan 的含义", config)
    assert isinstance(task, TaskIntent) and task.task == "解释 /plan 的含义"
    assert task.config is config
    compact = dispatch("/compact focus", config)
    assert isinstance(compact, CompactIntent) and compact.config is config
    confirm = dispatch("/approve-plan abc 2", config)
    assert isinstance(confirm, ConfirmPlanIntent) and confirm.plan == PlanRef("abc", 2)
    action = dispatch("/revise-plan abc 2 new  text", config)
    assert isinstance(action, CommandAction)
    assert action.argument == "abc 2 new  text"  # Existing CLI compatibility.
    assert action.arguments.plan == PlanRef("abc", 2)
    assert action.arguments.text == "new  text"


@pytest.mark.parametrize("text", ["", " ", "\n\t"])
def test_empty_input_never_becomes_a_task(text):
    assert BUILTIN_COMMANDS.parse(text) is None
    with pytest.raises(CommandError) as caught:
        dispatch(text, RunConfig())
    assert caught.value.code == "invalid_arguments"


def test_unknown_unsupported_and_unavailable_are_distinct():
    cases = [
        ("/missing", {}, "unknown_command"),
        ("/plan", {"host": "web"}, "unsupported_host"),
        ("/status", {"host": "evaluation"}, "unsupported_host"),
        ("/status", {"running": True}, "unavailable_state"),
        ("/plan", {"has_session": False}, "unavailable_state"),
    ]
    for text, context, code in cases:
        with pytest.raises(CommandError) as caught:
            dispatch(text, RunConfig(), **context)
        assert caught.value.code == code
        assert isinstance(caught.value, ValueError)
    assert BUILTIN_COMMANDS.parse("/help", has_session=False).name == "/help"


def test_registry_declares_host_visibility_and_running_support():
    registry = CommandRegistry()
    registry.register(
        CommandSpec(
            "/inspect",
            "Inspect progress",
            "/inspect",
            "query",
            hosts=("cli", "web"),
            allowed_while_running=True,
        )
    )
    assert registry.parse("/inspect", host="web", running=True).name == "/inspect"
    assert len(registry.specs("web")) == 1
    assert not registry.specs("evaluation")
    assert not BUILTIN_COMMANDS.specs("web")
    assert not BUILTIN_COMMANDS.specs("evaluation")


def test_help_inventory_has_each_builtin_exactly_once_and_is_read_only():
    assert set(COMMANDS) == {
        "/new",
        "/exit",
        "/context",
        "/status",
        "/help",
        "/skills",
        "/mcp",
        "/resume",
        "/config",
        "/permissions",
        "/plan",
        "/exit-plan",
        "/revise-plan",
        "/reject-plan",
        "/approve-plan",
        "/compact",
    }
    with pytest.raises(TypeError):
        COMMANDS["/injected"] = "injected"
    with pytest.raises(ValueError, match="frozen"):
        BUILTIN_COMMANDS.register(CommandSpec("/test", "Test", "/test", "query"))


def test_results_have_serializable_discriminators():
    error = CommandError("invalid_arguments", "/plan", "Specify a version", "/plan ID VERSION")
    results = (
        CommandData("/config", {"schema_version": 1, "values": {"max_steps": 20}}),
        HostActionResult("/resume", "resume", "last"),
        error.result,
    )
    values = json.loads(json.dumps([asdict(result) for result in results]))
    assert [value["kind"] for value in values] == ["data", "host_action", "error"]
    assert values[2]["code"] == "invalid_arguments"
    assert values[2]["usage"] == "/plan ID VERSION"
    with pytest.raises(FrozenInstanceError):
        error.result.message = "changed"


@pytest.mark.parametrize(
    "arguments",
    [
        {"plan_id": "id"},
        {"version": 1},
        {"plan_id": "id", "version": True},
        {"selector": " "},
        {"text": None},
    ],
)
def test_typed_argument_contract_rejects_inconsistent_values(arguments):
    with pytest.raises(ValueError):
        CommandArguments(**arguments)
