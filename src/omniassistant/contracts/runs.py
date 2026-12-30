import math
from dataclasses import asdict, dataclass, fields
from typing import Literal

from omniassistant.contracts.messages import Usage
from omniassistant.contracts.plans import PlanRef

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
    context_window: int = 1_000_000
    thinking: bool = False

    def __post_init__(self):
        if type(self.context_limit) is not int or self.context_limit <= 0:
            raise ValueError("context_limit must be a positive integer.")
        if (
            type(self.retain_ratio) not in (int, float)
            or type(self.compact_threshold) not in (int, float)
            or not 0 < self.retain_ratio < self.compact_threshold < 1
        ):
            raise ValueError("Expected 0 < retain_ratio < compact_threshold < 1.")
        if type(self.context_window) is not int or self.context_window <= 0:
            raise ValueError("context_window must be a positive integer.")
        if type(self.thinking) is not bool or type(self.auto_compact) is not bool:
            raise ValueError("thinking and auto_compact must be boolean.")
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("Model must not be empty.")
        for name in ("max_steps", "model_timeout_s", "tool_timeout_s", "max_output_tokens"):
            value = getattr(self, name)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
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


CONFIG_SOURCES = frozenset(
    {
        "default",
        "host",
        "dotenv",
        "environment",
        "cli",
        "user",
        "request",
        "model_config",
        "session",
        "caller",
        "legacy_worker",
    }
)


@dataclass(frozen=True)
class ResolvedConfig:
    """An immutable, non-secret execution snapshot with per-field provenance."""

    values: RunConfig
    sources: tuple[tuple[str, str], ...]

    def __post_init__(self):
        names = {field.name for field in fields(RunConfig)}
        if (
            not isinstance(self.values, RunConfig)
            or type(self.sources) is not tuple
            or any(
                type(pair) is not tuple
                or len(pair) != 2
                or any(not isinstance(item, str) for item in pair)
                for pair in self.sources
            )
        ):
            raise ValueError("Invalid configuration sources.")
        origins = dict(self.sources)
        if (
            set(origins) != names
            or len(self.sources) != len(names)
            or any(origin not in CONFIG_SOURCES for origin in origins.values())
        ):
            raise ValueError("Invalid configuration sources.")

    @classmethod
    def supplied(cls, config: RunConfig) -> "ResolvedConfig":
        return cls(config, tuple((field.name, "caller") for field in fields(RunConfig)))

    def snapshot(self) -> dict:
        return {"schema_version": 1, "values": asdict(self.values), "sources": dict(self.sources)}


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
    plan: PlanRef | None = None
    plan_status: str | None = None
    usage_report: dict | None = None
