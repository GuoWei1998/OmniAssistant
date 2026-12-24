"""Precedence and snapshot validation; permission policies are not configuration overrides."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from omniassistant.contracts.runs import CONFIG_SOURCES, ResolvedConfig, RunConfig

if TYPE_CHECKING:
    from omniassistant.config import Settings


@dataclass(frozen=True)
class ConfigLayer:
    source: str
    values: Mapping[str, object]


class ConfigService:
    @staticmethod
    def resolve(*layers: ConfigLayer) -> ResolvedConfig:
        values = asdict(RunConfig())
        sources = {name: "default" for name in values}
        for layer in layers:
            if layer.source not in CONFIG_SOURCES:
                raise ValueError("Invalid configuration source.")
            if set(layer.values) - values.keys():
                # Do not log arbitrary keys or values; they may contain credentials.
                raise ValueError("Unknown or protected execution configuration field.")
            for name, value in layer.values.items():
                values[name] = value
                sources[name] = layer.source
        return ResolvedConfig(RunConfig(**values), tuple(sources.items()))

    @classmethod
    def for_host(
        cls,
        settings: "Settings",
        *,
        host_defaults: Mapping[str, object] | None = None,
        user: Mapping[str, object] | None = None,
        request: Mapping[str, object] | None = None,
        request_source: str = "request",
    ) -> ResolvedConfig:
        layers = [ConfigLayer("host", host_defaults or {})]
        layers.extend(ConfigLayer(source, values) for source, values in settings.runtime_layers())
        layers.extend([ConfigLayer("user", user or {}), ConfigLayer(request_source, request or {})])
        return cls.resolve(*layers)

    @staticmethod
    def restore(snapshot: Mapping) -> ResolvedConfig:
        if (
            not isinstance(snapshot, Mapping)
            or type(snapshot.get("schema_version")) is not int
            or snapshot.get("schema_version") != 1
        ):
            raise ValueError("Unsupported execution configuration version.")
        values, sources = snapshot.get("values"), snapshot.get("sources")
        names = asdict(RunConfig()).keys()
        if not isinstance(values, dict) or set(values) != names or not isinstance(sources, dict):
            raise ValueError("Incomplete execution configuration snapshot.")
        return ResolvedConfig(RunConfig(**values), tuple(sources.items()))

    @classmethod
    def for_worker(cls, model_snapshot: Mapping, settings: "Settings") -> ResolvedConfig:
        if "runtime_config" in model_snapshot:
            resolved = cls.restore(model_snapshot["runtime_config"])
            config = resolved.values
            if (
                config.model != model_snapshot["model_id"]
                or config.context_limit != model_snapshot["default_limit"]
                or config.context_window != model_snapshot["context_window"]
            ):
                raise ValueError("Model and execution configuration snapshots disagree.")
            return resolved
        # Pre-upgrade queued Runs only captured the model. Preserve their previous behavior,
        # label the Worker-time thinking choice, and never use this path for a malformed v1.
        return cls.resolve(
            ConfigLayer("legacy_worker", {"thinking": settings.thinking}),
            ConfigLayer(
                "model_config",
                {
                    "model": model_snapshot["model_id"],
                    "context_limit": model_snapshot["default_limit"],
                    "context_window": model_snapshot["context_window"],
                },
            ),
        )
