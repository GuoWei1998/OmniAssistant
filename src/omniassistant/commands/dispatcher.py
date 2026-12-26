"""Compatibility adapter from validated commands to existing CLI and runtime inputs."""

from dataclasses import dataclass, field
from types import MappingProxyType

from omniassistant.commands.builtins import BUILTIN_COMMANDS
from omniassistant.contracts.commands import CommandArguments, CommandError, CommandHost
from omniassistant.contracts.requests import CompactIntent, ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig

# Includes execution commands too: help is generated from the same frozen registry.
COMMANDS = MappingProxyType({spec.name: spec.name[1:] for spec in BUILTIN_COMMANDS.specs("cli")})


@dataclass(frozen=True)
class CommandAction:
    name: str
    argument: str = ""
    arguments: CommandArguments = field(default_factory=CommandArguments)


def dispatch(
    text: str,
    config: RunConfig,
    *,
    host: CommandHost = "cli",
    running: bool = False,
    has_session: bool = True,
) -> CommandAction | TaskIntent | CompactIntent | ConfirmPlanIntent:
    request = BUILTIN_COMMANDS.parse(text, host=host, running=running, has_session=has_session)
    if request is None:
        if not text.strip():
            raise CommandError("invalid_arguments", "", "Input must not be empty.")
        return TaskIntent(text, config)
    if request.name == "/approve-plan":
        return ConfirmPlanIntent(request.arguments.plan, config)
    if request.name == "/compact":
        return CompactIntent(request.arguments.text, config)
    parts = text.split(maxsplit=1)
    # Retain raw arguments until the CLI handlers migrate in the next implementation step.
    return CommandAction(request.name[1:], parts[1] if len(parts) == 2 else "", request.arguments)
