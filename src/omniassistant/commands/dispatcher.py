"""Parse user commands before a host routes the resulting intent."""

from dataclasses import dataclass
from typing import Literal

from omniassistant.contracts.plans import PlanRef
from omniassistant.contracts.requests import CompactIntent, ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunConfig

Action = Literal[
    "new",
    "exit",
    "context",
    "status",
    "help",
    "resume",
    "config",
    "permissions",
    "plan",
    "exit-plan",
    "revise-plan",
    "reject-plan",
]

COMMANDS: dict[str, Action] = {
    "/new": "new",
    "/exit": "exit",
    "/context": "context",
    "/status": "status",
    "/help": "help",
    "/resume": "resume",
    "/config": "config",
    "/permissions": "permissions",
    "/plan": "plan",
    "/exit-plan": "exit-plan",
    "/revise-plan": "revise-plan",
    "/reject-plan": "reject-plan",
}


@dataclass(frozen=True)
class CommandAction:
    name: Action
    argument: str = ""


def dispatch(
    text: str, config: RunConfig
) -> CommandAction | TaskIntent | CompactIntent | ConfirmPlanIntent:
    parts = text.split(maxsplit=1)
    name = parts[0] if parts else ""
    argument = parts[1] if len(parts) == 2 else ""
    if name == "/approve-plan":
        values = argument.split()
        if len(values) != 2:
            raise ValueError("Use /approve-plan PLAN_ID VERSION.")
        return ConfirmPlanIntent(PlanRef(values[0], int(values[1])), config)
    if name == "/compact":
        return CompactIntent(argument, config)
    if name in COMMANDS:
        action = COMMANDS[name]
        if argument and action not in ("resume", "plan", "revise-plan", "reject-plan"):
            raise ValueError(f"{name} takes no arguments.")
        return CommandAction(action, argument)
    if name.startswith("/"):
        raise ValueError(f"Unknown command: {name}. Use /help.")
    return TaskIntent(text, config)
