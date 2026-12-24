"""Trusted permission rules, separate from model input and execution configuration."""

from dataclasses import dataclass
from typing import Literal

Decision = Literal["allow", "deny", "ask"]


@dataclass(frozen=True)
class PermissionRule:
    tool: str
    decision: Decision
    environment: str = "*"

    def __post_init__(self):
        if (
            not isinstance(self.tool, str)
            or not self.tool
            or ("*" in self.tool and self.tool != "*")
            or self.decision not in ("allow", "deny", "ask")
            or self.environment not in ("*", "local", "sandbox", "evaluation")
        ):
            raise ValueError("Invalid permission rule.")

    def matches(self, tool: str, environment: str) -> bool:
        return self.tool in ("*", tool) and self.environment in ("*", environment)


def validate_rules(rules: tuple[PermissionRule, ...]) -> None:
    if type(rules) is not tuple or any(not isinstance(rule, PermissionRule) for rule in rules):
        raise ValueError("Permission rules must be an immutable tuple of PermissionRule values.")
