"""Mutable state for one runtime invocation."""

from dataclasses import dataclass

from omniassistant.contracts.messages import Usage


@dataclass
class RunContext:
    step: int = 0
    pending_batch: bool = False
    final_text: str = ""
    usage: Usage | None = None

    def add_usage(self, usage: Usage):
        self.usage = usage if self.usage is None else self.usage.plus(usage)
