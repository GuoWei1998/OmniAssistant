"""Tool policy and approval with host-owned decisions."""

from dataclasses import asdict
from typing import Literal

from omniassistant.permissions.protocol import ApprovalHandler, ApprovalRequest

Decision = Literal["allow", "deny", "ask"]


class PermissionService:
    def evaluate(self, requires_approval: bool) -> Decision:
        return "ask" if requires_approval else "allow"


class ApprovalService:
    def __init__(self, handler: ApprovalHandler, events):
        self.handler = handler
        self.events = events

    async def approve(self, request: ApprovalRequest) -> bool:
        self.events.emit("approval.requested", asdict(request), request.step)
        approved = await self.handler.approve(request)
        self.events.emit(
            "approval.resolved",
            {"call_id": request.call_id, "approved": approved},
            request.step,
        )
        return approved is True
