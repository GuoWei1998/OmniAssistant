from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ApprovalRequest:
    call_id: str
    tool_name: str
    arguments: dict
    workspace: str
    preview: str
    step: int = 0
    policy_revision: int = 0


class ApprovalHandler(Protocol):
    async def approve(self, request: ApprovalRequest) -> bool: ...
