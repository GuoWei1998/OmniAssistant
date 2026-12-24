from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import uuid4


@dataclass(frozen=True)
class ApprovalDecision:
    """A host may preserve an explicit timeout instead of reducing every result to bool."""

    status: Literal["approved", "denied", "timeout"]

    def __post_init__(self):
        if self.status not in ("approved", "denied", "timeout"):
            raise ValueError("Invalid approval decision.")


@dataclass(frozen=True)
class ApprovalRequest:
    call_id: str
    tool_name: str
    arguments: dict
    workspace: str
    preview: str
    step: int = 0
    policy_revision: int = 0
    approval_id: str = field(default_factory=lambda: str(uuid4()))
    expires_at: float | None = None


class ApprovalHandler(Protocol):
    async def approve(self, request: ApprovalRequest) -> bool | ApprovalDecision: ...
