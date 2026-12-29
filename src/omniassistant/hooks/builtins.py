"""Small reviewed handlers; host configuration selects names, never source files."""

import json
from pathlib import PurePosixPath

from omniassistant.contracts.hooks import HookHandlerSpec, HookResult
from omniassistant.hooks.registry import HookRegistry


async def observe(context, options):
    """Emit lifecycle metadata through the runner's ordinary events."""
    return HookResult()


async def protect_paths(context, options):
    """An extra write_file check, not an ACL for commands or external MCP services."""
    if context.data.get("tool") != "write_file":
        return HookResult()
    path = PurePosixPath(context.data["arguments"]["path"])
    if path.is_absolute() or ".." in path.parts:
        return HookResult("block", "non_relative_path")
    for entry in options["paths"]:
        protected = PurePosixPath(entry)
        if path == protected or protected in path.parents:
            return HookResult("block", "protected_path")
    return HookResult()


def builtin_registry(specs=()):
    registry = HookRegistry(
        specs,
        (
            HookHandlerSpec("observe", "v1", observe),
            HookHandlerSpec("protect_paths", "v1", protect_paths),
        ),
    )
    for spec in specs:
        options = json.loads(spec.options_json)
        if spec.handler == "observe":
            valid = not options
        else:
            paths = options.get("paths")
            valid = (
                spec.event == "before_tool"
                and isinstance(paths, list)
                and 1 <= len(paths) <= 64
                and set(options) == {"paths"}
                and all(
                    isinstance(path, str)
                    and path
                    and len(path) <= 512
                    and not PurePosixPath(path).is_absolute()
                    and ".." not in PurePosixPath(path).parts
                    for path in paths
                )
            )
        if not valid:
            raise ValueError("Invalid built-in Hook options or event.")
    return registry
