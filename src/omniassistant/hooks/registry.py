"""Immutable host-selected handlers; configuration cannot import executable code."""

import inspect
import json
import math
import re
from dataclasses import replace
from hashlib import sha256
from types import MappingProxyType

from omniassistant.contracts.hooks import HOOK_EVENTS, HookHandlerSpec, HookSpec


def identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", value)


class HookRegistry:
    def __init__(self, specs=(), handlers=(), *, trigger_timeout_s=5):
        if (
            type(trigger_timeout_s) not in (int, float)
            or not math.isfinite(trigger_timeout_s)
            or not 0 < trigger_timeout_s <= 30
            or len(specs) > 32
        ):
            raise ValueError("Invalid Hook limits.")
        definitions = {}
        for handler in handlers:
            if (
                type(handler) is not HookHandlerSpec
                or not identifier(handler.name)
                or not identifier(handler.version)
                or not inspect.iscoroutinefunction(handler.callback)
                or handler.name in definitions
            ):
                raise ValueError("Invalid or duplicate Hook handler.")
            definitions[handler.name] = handler
        normalized, names = [], set()
        for spec in specs:
            if (
                type(spec) is not HookSpec
                or not identifier(spec.name)
                or spec.name in names
                or not isinstance(spec.event, str)
                or spec.event not in HOOK_EVENTS
                or not isinstance(spec.handler, str)
                or spec.handler not in definitions
                or type(spec.tools) is not tuple
                or len(spec.tools) > 32
                or any(
                    not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name)
                    for name in spec.tools
                )
                or len(set(spec.tools)) != len(spec.tools)
                or (spec.tools and spec.event not in {"before_tool", "after_tool"})
                or type(spec.timeout_s) not in (int, float)
                or not math.isfinite(spec.timeout_s)
                or not 0 < spec.timeout_s <= 30
                or not isinstance(spec.options_json, str)
                or len(spec.options_json.encode()) > 8192
            ):
                raise ValueError("Invalid Hook specification.")
            try:
                options = json.loads(spec.options_json)
                if not isinstance(options, dict):
                    raise ValueError()
                encoded = json.dumps(options, sort_keys=True, allow_nan=False)
            except (ValueError, TypeError, RecursionError):
                raise ValueError("Invalid Hook options.") from None
            normalized.append(replace(spec, timeout_s=float(spec.timeout_s), options_json=encoded))
            names.add(spec.name)
        self._specs = tuple(normalized)
        self._handlers = MappingProxyType(definitions)
        self._trigger_timeout_s = float(trigger_timeout_s)

    @property
    def trigger_timeout_s(self):
        return self._trigger_timeout_s

    def match(self, event, tool=None):
        return tuple(
            spec
            for spec in self._specs
            if spec.event == event and (not spec.tools or tool in spec.tools)
        )

    def handler(self, name):
        return self._handlers[name].callback

    def manifest(self):
        return [
            {
                "name": spec.name,
                "event": spec.event,
                "handler": spec.handler,
                "version": self._handlers[spec.handler].version,
                "tools": list(spec.tools),
                "timeout_s": spec.timeout_s,
                "options_digest": sha256(spec.options_json.encode()).hexdigest(),
            }
            for spec in self._specs
        ]

    @property
    def digest(self):
        if not self._specs:
            return None  # Old plans without Hooks remain valid with an empty registry.
        raw = json.dumps(
            {"schema_version": 1, "hooks": self.manifest(), "timeout": self.trigger_timeout_s},
            sort_keys=True,
        )
        return sha256(raw.encode()).hexdigest()


def load_specs(raw):
    try:
        if len(raw.encode()) > 64 * 1024:
            raise ValueError()
        items = json.loads(raw)
        if not isinstance(items, list) or len(items) > 32:
            raise ValueError()
        specs = []
        for item in items:
            if not isinstance(item, dict) or set(item) - {
                "name",
                "event",
                "handler",
                "tools",
                "timeout_s",
                "options",
            }:
                raise ValueError()
            if not isinstance(item.get("tools", []), list):
                raise ValueError()
            specs.append(
                HookSpec(
                    item["name"],
                    item["event"],
                    item["handler"],
                    tuple(item.get("tools", [])),
                    item.get("timeout_s", 1),
                    json.dumps(item.get("options", {}), allow_nan=False),
                )
            )
        return tuple(specs)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ValueError("Invalid OMNIASSISTANT_HOOKS configuration.") from None
