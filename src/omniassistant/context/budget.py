"""All input sizes are estimates until the provider returns usage."""

import json
from dataclasses import asdict, dataclass

from omniassistant.contracts.messages import Message
from omniassistant.contracts.runs import RunConfig


def estimate(value) -> int:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return (len(raw) + 2) // 3


def message_size(message: Message) -> int:
    data = asdict(message)
    if message.role == "user":
        data.pop("provider_state")  # Summary bookkeeping is never sent to DeepSeek.
    return estimate(data)


@dataclass(frozen=True)
class Budget:
    window: int
    hard: int
    trigger: int
    retain: int

    @classmethod
    def for_request(cls, window: int, config: RunConfig):
        window = min(window, config.context_limit)
        available = window - config.max_output_tokens
        return cls(
            window,
            available - 1024,
            int(available * config.compact_threshold),
            max(0, int(available * config.retain_ratio)),
        )


def tail_start(history: list[Message], retain: int) -> int:
    index, total = len(history), 0
    while index and total < retain:
        index -= 1
        total += message_size(history[index])
    while 0 < index < len(history) and history[index].role == "tool":
        index -= 1
    return index
