"""Borrowed read access and a live intersection with the parent's effective rules."""

from dataclasses import replace

from omniassistant.errors import ToolError
from omniassistant.permissions.service import PermissionService, PermissionVerdict
from omniassistant.services.workspace.read_only import ReadOnlyWorkspace


class BorrowedReadOnlyWorkspace(ReadOnlyWorkspace):
    @staticmethod
    def _deny():
        raise ToolError("subagent_read_only", "Analysis subagents cannot write or run commands.")

    async def close(self):
        pass  # Only the parent owns the underlying environment.


class InheritedPermissions(PermissionService):
    def __init__(self, parent, rules):
        super().__init__()
        self.parent, self.rules = parent, rules

    def evaluate(self, tool, environment, requires_approval, task_rules=(), *, mode="execute"):
        parent = self.parent.evaluate(tool, environment, requires_approval, self.rules, mode=mode)
        if tool not in {"read_file", "search_code"}:
            return PermissionVerdict("deny", parent.revision, ("subagent_read_only",))
        if parent.decision == "ask":
            return replace(parent, decision="deny", sources=("subagent_approval_required",))
        return parent

    def snapshot(self, task_rules=(), *, mode="execute"):
        return {**self.parent.snapshot(self.rules, mode=mode), "capability": "read_only_analysis"}
