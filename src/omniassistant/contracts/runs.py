import math
from dataclasses import dataclass
from typing import Literal

from omniassistant.contracts.messages import Usage

RunStatus = Literal["completed", "failed", "cancelled", "limited"]


@dataclass(frozen=True)
class RunConfig:
    model: str = "deepseek-flash"
    max_steps: int = 80
    model_timeout_s: float = 60
    tool_timeout_s: float = 30
    max_output_tokens: int = 8192
    max_retries: int = 2
    max_file_bytes: int = 1024 * 1024
    max_result_bytes: int = 20 * 1024

    context_limit: int = 200_000
    compact_threshold: float = 0.8
    retain_ratio: float = 0.2
    auto_compact: bool = True

    def __post_init__(self):
        if type(self.context_limit) is not int or self.context_limit <= 0:
            raise ValueError("context_limit must be a positive integer.")
        if not 0 < self.retain_ratio < self.compact_threshold < 1:
            raise ValueError("Expected 0 < retain_ratio < compact_threshold < 1.")
        if not self.model.strip():
            raise ValueError("Model must not be empty.")
        for name in ("max_steps", "model_timeout_s", "tool_timeout_s", "max_output_tokens"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive.")
        for name in (
            "max_steps",
            "max_output_tokens",
            "max_retries",
            "max_file_bytes",
            "max_result_bytes",
        ):
            if type(getattr(self, name)) is not int:
                raise ValueError(f"{name} must be an integer.")
        if self.max_retries < 0 or self.max_file_bytes < 1 or self.max_result_bytes < 1024:
            raise ValueError("Invalid retry or output limits (result limit must be >= 1024).")


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: RunStatus
    stop_reason: str
    steps: int
    usage: Usage
    log_path: str
    final_text: str = ""
    error: str | None = None
    export_path: str | None = None
    context_report: dict | None = None
