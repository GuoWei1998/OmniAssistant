"""Command specifications and pure parsing, independent of hosts and runtime."""

import re
from dataclasses import asdict, dataclass
from typing import Literal

from omniassistant.contracts.commands import (
    CommandArguments,
    CommandError,
    CommandHost,
    CommandKind,
    CommandRequest,
)


@dataclass(frozen=True)
class ParameterSpec:
    name: Literal["selector", "plan_id", "version", "text"]
    kind: Literal["string", "positive_integer"] = "string"
    remainder: bool = False


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    usage: str
    kind: CommandKind
    parameters: tuple[ParameterSpec, ...] = ()
    # Explicit arities support paired optional arguments such as /plan [ID VERSION].
    arities: tuple[int, ...] = (0,)
    hosts: tuple[CommandHost, ...] = ("cli",)
    requires_session: bool = True
    allowed_while_running: bool = False

    def __post_init__(self):
        names = [parameter.name for parameter in self.parameters]
        if (
            not re.fullmatch(r"/[a-z][a-z0-9-]*", self.name)
            or not self.description.strip()
            or not self.usage.startswith(self.name)
            or self.kind not in ("query", "control", "host", "execution")
            or type(self.parameters) is not tuple
            or len(set(names)) != len(names)
            or any(name not in ("selector", "plan_id", "version", "text") for name in names)
            or any(
                parameter.kind not in ("string", "positive_integer")
                or (parameter.kind == "positive_integer" and parameter.name != "version")
                or (parameter.name == "version" and parameter.kind != "positive_integer")
                or (parameter.remainder and parameter.name != "text")
                for parameter in self.parameters
            )
            or any(parameter.remainder for parameter in self.parameters[:-1])
            or type(self.arities) is not tuple
            or not self.arities
            or len(set(self.arities)) != len(self.arities)
            or any(type(n) is not int or not 0 <= n <= len(names) for n in self.arities)
            or type(self.hosts) is not tuple
            or not self.hosts
            or len(set(self.hosts)) != len(self.hosts)
            or any(host not in ("cli", "web", "evaluation") for host in self.hosts)
            or type(self.requires_session) is not bool
            or type(self.allowed_while_running) is not bool
            or (("plan_id" in names) != ("version" in names))
            or any(("plan_id" in names[:n]) != ("version" in names[:n]) for n in self.arities)
        ):
            raise ValueError("Invalid command specification.")

    def parse_arguments(self, raw: str) -> CommandArguments:
        count = len(self.parameters)
        if count and self.parameters[-1].remainder:
            values = raw.split(maxsplit=count - 1) if count > 1 else [raw] if raw else []
        else:
            values = raw.split()
        if len(values) not in self.arities:
            message = f"{self.name} takes no arguments." if not count else f"Use {self.usage}."
            raise CommandError("invalid_arguments", self.name, message, self.usage)
        parsed = {}
        for parameter, value in zip(self.parameters, values, strict=False):
            if parameter.kind == "positive_integer":
                try:
                    if not re.fullmatch(r"[0-9]+", value):
                        raise ValueError()
                    value = int(value)
                    if value < 1:
                        raise ValueError()
                except ValueError:
                    raise CommandError(
                        "invalid_arguments",
                        self.name,
                        "Plan version must be a positive integer.",
                        self.usage,
                    ) from None
            parsed[parameter.name] = value
        return CommandArguments(**parsed)

    def validate_arguments(self, arguments: CommandArguments):
        """Keep direct typed callers subject to the same parameter shape as text input."""
        supplied = {
            name for name, value in asdict(arguments).items() if value is not None and value != ""
        }
        expected = {parameter.name for parameter in self.parameters[: len(supplied)]}
        if len(supplied) not in self.arities or supplied != expected:
            raise CommandError("invalid_arguments", self.name, f"Use {self.usage}.", self.usage)


class CommandRegistry:
    def __init__(self):
        self._specs: dict[str, CommandSpec] = {}
        self._frozen = False

    def register(self, spec: CommandSpec):
        if self._frozen:
            raise ValueError("Command registry is frozen.")
        if spec.name in self._specs:
            raise ValueError(f"Duplicate command: {spec.name}.")
        self._specs[spec.name] = spec

    def freeze(self):
        self._frozen = True

    def specs(self, host: CommandHost | None = None) -> tuple[CommandSpec, ...]:
        return tuple(spec for spec in self._specs.values() if host is None or host in spec.hosts)

    def parse(
        self,
        text: str,
        *,
        host: CommandHost = "cli",
        running: bool = False,
        has_session: bool = True,
    ) -> CommandRequest | None:
        parts = text.split(maxsplit=1)
        if not parts or not parts[0].startswith("/"):
            return None
        name = parts[0]
        spec = self.resolve(name, host=host, running=running, has_session=has_session)
        arguments = spec.parse_arguments(parts[1] if len(parts) > 1 else "")
        return CommandRequest(name, arguments)

    def resolve(
        self,
        name: str,
        *,
        host: CommandHost = "cli",
        running: bool = False,
        has_session: bool = True,
    ) -> CommandSpec:
        """Apply availability checks to both parsed and directly constructed requests."""
        spec = self._specs.get(name)
        if spec is None:
            raise CommandError("unknown_command", name, f"Unknown command: {name}. Use /help.")
        if host not in spec.hosts:
            raise CommandError("unsupported_host", name, f"{name} is not supported by {host}.")
        if (spec.requires_session and not has_session) or (
            running and not spec.allowed_while_running
        ):
            raise CommandError("unavailable_state", name, f"{name} is unavailable in this state.")
        return spec
