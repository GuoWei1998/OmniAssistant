"""Permission policy decides eligibility; approval only resolves an ask decision."""

import asyncio
import math
import time
from dataclasses import asdict, dataclass, replace
from typing import Literal

from omniassistant.contracts.modes import RunMode, tool_available, validate_mode
from omniassistant.contracts.permissions import Decision, PermissionRule, validate_rules
from omniassistant.errors import EventLogError
from omniassistant.permissions.protocol import ApprovalDecision, ApprovalHandler, ApprovalRequest


@dataclass(frozen=True)
class PermissionVerdict:
    decision: Decision
    revision: int
    sources: tuple[str, ...]


class PermissionService:
    def __init__(
        self,
        *,
        host_rules: tuple[PermissionRule, ...] = (),
        user_rules: tuple[PermissionRule, ...] = (),
    ):
        validate_rules(host_rules)
        validate_rules(user_rules)
        self._host = host_rules
        self._user = user_rules
        self._revision = 0

    def replace_rules(self, *, host_rules=None, user_rules=None):
        """Trusted host control: revoke/update rules, invalidating outstanding approvals."""
        host = self._host if host_rules is None else host_rules
        user = self._user if user_rules is None else user_rules
        validate_rules(host)
        validate_rules(user)
        if (host, user) != (self._host, self._user):
            self._host, self._user = host, user
            self._revision += 1

    def evaluate(
        self,
        tool: str,
        environment: str,
        requires_approval: bool,
        task_rules: tuple[PermissionRule, ...] = (),
        *,
        mode: RunMode = "execute",
    ) -> PermissionVerdict:
        validate_rules(task_rules)
        if not tool_available(mode, tool):
            return PermissionVerdict("deny", self._revision, ("mode",))
        # Tool requirements are a floor: even an explicit allow cannot remove an ask.
        matches = [("tool", "ask" if requires_approval else "allow")]
        for source, rules in (("host", self._host), ("user", self._user), ("task", task_rules)):
            matches.extend(
                (source, rule.decision) for rule in rules if rule.matches(tool, environment)
            )
        decision = max((value for _, value in matches), key={"allow": 0, "ask": 1, "deny": 2}.get)
        sources = tuple(dict.fromkeys(source for source, value in matches if value == decision))
        return PermissionVerdict(decision, self._revision, sources)

    def snapshot(
        self, task_rules: tuple[PermissionRule, ...] = (), *, mode: RunMode = "execute"
    ) -> dict:
        validate_mode(mode)
        validate_rules(task_rules)
        return {
            "schema_version": 1,
            "revision": self._revision,
            "mode": mode,
            "rules": {
                source: [asdict(rule) for rule in rules]
                for source, rules in (
                    ("host", self._host),
                    ("user", self._user),
                    ("task", task_rules),
                )
            },
        }


@dataclass(frozen=True)
class ApprovalOutcome:
    status: Literal["approved", "denied", "timeout", "unavailable", "invalid_response"]
    deadline: float  # Process-local monotonic deadline; never restored from a log.

    @property
    def approved(self) -> bool:
        return self.status == "approved"

    @property
    def expired(self) -> bool:
        return time.monotonic() >= self.deadline


class ApprovalService:
    def __init__(self, handler: ApprovalHandler, events, *, timeout_s: float = 300):
        if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("Approval timeout must be finite and positive.")
        self.handler = handler
        self.events = events
        self.timeout_s = timeout_s

    def resolved(self, request, status):
        self.events.emit(
            "approval.resolved",
            {
                "call_id": request.call_id,
                "approval_id": request.approval_id,
                "approved": status == "approved",
                "status": status,
            },
            request.step,
        )

    async def approve(self, request: ApprovalRequest) -> ApprovalOutcome:
        deadline = time.monotonic() + self.timeout_s
        request = replace(request, expires_at=time.time() + self.timeout_s)
        self.events.emit("approval.requested", asdict(request), request.step)
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                result = await self.handler.approve(request)
            if time.monotonic() >= deadline:
                status = "timeout"
            elif isinstance(result, ApprovalDecision):
                status = result.status
            elif type(result) is bool:
                status = "approved" if result else "denied"
            else:
                status = "invalid_response"
        except asyncio.CancelledError:
            self.resolved(request, "cancelled")
            raise
        except EventLogError:
            raise
        except TimeoutError:
            status = "timeout"
        except Exception:
            # Do not expose callback exception text: connection errors may contain credentials.
            status = "unavailable"
        self.resolved(request, status)
        return ApprovalOutcome(status, deadline)
