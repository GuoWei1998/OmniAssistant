"""Connection settings and explicitly sourced runtime options at the host boundary."""

import json
import os
from dataclasses import dataclass, field

from dotenv import dotenv_values

from omniassistant.contracts.hooks import HookSpec
from omniassistant.contracts.permissions import PermissionRule
from omniassistant.contracts.tasks import TaskLimits
from omniassistant.hooks.builtins import builtin_registry
from omniassistant.hooks.registry import load_specs
from omniassistant.integrations.mcp.config import ServerConfig, load_servers

# Field -> (environment variable, conversion); connection secrets never enter RunConfig.
RUNTIME_ENV = {
    "model": ("OMNIASSISTANT_MODEL", str),
    "context_window": ("OMNIASSISTANT_CONTEXT_WINDOW", int),
    "thinking": ("OMNIASSISTANT_THINKING", bool),
    "context_limit": ("OMNIASSISTANT_CONTEXT_LIMIT", int),
    "compact_threshold": ("OMNIASSISTANT_COMPACT_THRESHOLD", float),
    "retain_ratio": ("OMNIASSISTANT_RETAIN_RATIO", float),
    "auto_compact": ("OMNIASSISTANT_AUTO_COMPACT", bool),
    "max_steps": ("OMNIASSISTANT_MAX_STEPS", int),
    "model_timeout_s": ("OMNIASSISTANT_MODEL_TIMEOUT", float),
    "tool_timeout_s": ("OMNIASSISTANT_TOOL_TIMEOUT", float),
    "max_output_tokens": ("OMNIASSISTANT_MAX_OUTPUT_TOKENS", int),
    "max_retries": ("OMNIASSISTANT_MAX_RETRIES", int),
    "max_file_bytes": ("OMNIASSISTANT_MAX_FILE_BYTES", int),
    "max_result_bytes": ("OMNIASSISTANT_MAX_RESULT_BYTES", int),
}


@dataclass(frozen=True)
class Settings:
    api_key: str = field(repr=False)
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-flash"
    context_window: int = 1_000_000
    thinking: bool = False
    agent_env_url: str = ""
    agent_env_token: str = field(default="", repr=False)
    context_limit: int = 200_000
    compact_threshold: float = 0.8
    retain_ratio: float = 0.2
    auto_compact: bool = True
    run_overrides: tuple[tuple[str, object], ...] = field(default=(), repr=False)
    sources: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    permission_rules: tuple[PermissionRule, ...] = ()
    mcp_servers: tuple[ServerConfig, ...] = field(default=(), repr=False)
    hooks: tuple[HookSpec, ...] = field(default=(), repr=False)
    subagents_enabled: bool = True
    task_limits: TaskLimits = field(default_factory=TaskLimits)

    def context_options(self) -> dict:
        return {
            key: getattr(self, key)
            for key in ("context_limit", "compact_threshold", "retain_ratio", "auto_compact")
        }

    def runtime_layers(self) -> list[tuple[str, dict]]:
        defaults = Settings(api_key="")
        sources = dict(self.sources)
        values = dict(self.run_overrides)
        for key in RUNTIME_ENV:
            if hasattr(self, key):
                value = getattr(self, key)
                if key in sources or value != getattr(defaults, key):
                    values[key] = value
        return [(sources.get(key, "host"), {key: value}) for key, value in values.items()]

    @classmethod
    def load(cls, env_file: str = ".env") -> "Settings":
        # Explicit file only; no ancestor search, environment mutation or value interpolation.
        local = dotenv_values(env_file, interpolate=False)
        environment = dict(os.environ)

        def value(key, default=""):
            return environment[key] if key in environment else local.get(key) or default

        configured = {}
        sources = {}
        for name, (key, convert) in RUNTIME_ENV.items():
            if key not in environment and local.get(key) is None:
                continue
            raw = value(key)
            if convert is bool:
                if raw.lower() not in {"true", "false"}:
                    raise ValueError(f"{key} must be true or false.")
                converted = raw.lower() == "true"
            else:
                try:
                    converted = convert(raw)
                except (ValueError, TypeError) as error:
                    raise ValueError(f"Invalid {key} value.") from error
            configured[name] = converted
            sources[name] = "environment" if key in environment else "dotenv"
        primary = set(cls.__dataclass_fields__) - {"run_overrides", "sources"}
        try:
            rules = json.loads(value("OMNIASSISTANT_PERMISSION_RULES") or "[]")
            if not isinstance(rules, list):
                raise ValueError()
            permission_rules = tuple(PermissionRule(**rule) for rule in rules)
        except (ValueError, TypeError) as error:
            raise ValueError("Invalid OMNIASSISTANT_PERMISSION_RULES configuration.") from error
        settings = cls(
            api_key=value("OMNIASSISTANT_API_KEY") or value("DEEPSEEK_API_KEY"),
            base_url=value("OMNIASSISTANT_BASE_URL", "https://api.deepseek.com"),
            agent_env_url=value("OMNIASSISTANT_AGENT_ENV_URL"),
            agent_env_token=value("OMNIASSISTANT_AGENT_ENV_TOKEN"),
            **{key: val for key, val in configured.items() if key in primary},
            run_overrides=tuple(
                (key, val) for key, val in configured.items() if key not in primary
            ),
            sources=tuple(sources.items()),
            permission_rules=permission_rules,
            mcp_servers=load_servers(value("OMNIASSISTANT_MCP_SERVERS") or "[]", value),
            hooks=load_specs(value("OMNIASSISTANT_HOOKS") or "[]"),
            subagents_enabled=value("OMNIASSISTANT_SUBAGENTS_ENABLED", "true").lower() == "true",
            task_limits=load_task_limits(value("OMNIASSISTANT_TASK_LIMITS") or "{}"),
        )
        if value("OMNIASSISTANT_SUBAGENTS_ENABLED", "true").lower() not in {"true", "false"}:
            raise ValueError("OMNIASSISTANT_SUBAGENTS_ENABLED must be true or false.")
        builtin_registry(settings.hooks)
        # Validate all execution fields even when the caller only asks to describe settings.
        from omniassistant.configuration import ConfigService

        ConfigService.for_host(settings)
        return settings


def load_task_limits(raw):
    try:
        if len(raw.encode()) > 4096:
            raise ValueError()
        options = json.loads(raw)
        if not isinstance(options, dict):
            raise ValueError()
        return TaskLimits(**options)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Invalid OMNIASSISTANT_TASK_LIMITS configuration.") from None
