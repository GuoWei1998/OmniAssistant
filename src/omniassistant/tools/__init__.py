"""Built-in coding tools and their shared guarded execution pipeline."""

from omniassistant.tools.base import ToolRegistry
from omniassistant.tools.command import ExecuteCommand
from omniassistant.tools.files import ReadFile, SearchCode, WriteFile


def coding_tools() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in (ReadFile(), WriteFile(), SearchCode(), ExecuteCommand()):
        registry.register(tool)
    return registry
