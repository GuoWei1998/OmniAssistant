"""Parse user commands before a host routes the resulting intent."""

from dataclasses import dataclass
from typing import Literal

from omniassistant.contracts.requests import CompactIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig

Action = Literal["new", "exit", "context", "status", "help", "resume", "config", "permissions"]

COMMANDS: dict[str, Action] = {
    "/new": "new",
    "/exit": "exit",
    "/context": "context",
    "/status": "status",
    "/help": "help",
    "/resume": "resume",
    "/config": "config",
    "/permissions": "permissions",
}


@dataclass(frozen=True)
class CommandAction:
    name: Action
    argument: str = ""


def dispatch(text: str, config: RunConfig) -> CommandAction | TaskIntent | CompactIntent:
    parts = text.split(maxsplit=1)
    name = parts[0] if parts else ""
    argument = parts[1] if len(parts) == 2 else ""
    if name == "/compact":
        return CompactIntent(argument, config)
    if name in COMMANDS:
        action = COMMANDS[name]
        if argument and action != "resume":
            raise ValueError(f"{name} takes no arguments.")
        return CommandAction(action, argument)
    if name.startswith("/"):
        raise ValueError(f"Unknown command: {name}. Use /help.")
    return TaskIntent(text, config)
