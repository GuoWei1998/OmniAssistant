"""Explicit host review of a persisted plan; unrelated to automatic tool approval."""

from dataclasses import dataclass
from typing import Literal, Protocol

from omniassistant.contracts.plans import PlanVersion


@dataclass(frozen=True)
class PlanReviewRequest:
    plan: PlanVersion
    run_id: str


@dataclass(frozen=True)
class PlanReviewDecision:
    action: Literal["approve", "revise", "cancel"]
    feedback: str = ""

    def __post_init__(self):
        if self.action not in ("approve", "revise", "cancel") or not isinstance(self.feedback, str):
            raise ValueError("Invalid plan review decision.")
        if len(self.feedback.encode()) > 16000:
            raise ValueError("Plan feedback exceeds 16 KiB.")


class PlanReviewer(Protocol):
    async def review(self, request: PlanReviewRequest) -> PlanReviewDecision: ...
