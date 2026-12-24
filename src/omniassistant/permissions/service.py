"""Permission policy decides eligibility; approval only resolves an ask decision."""

from dataclasses import asdict, dataclass

from omniassistant.contracts.permissions import Decision, PermissionRule, validate_rules
from omniassistant.permissions.protocol import ApprovalHandler, ApprovalRequest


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
    ) -> PermissionVerdict:
        validate_rules(task_rules)
        # Tool requirements are a floor: even an explicit allow cannot remove an ask.
        matches = [("tool", "ask" if requires_approval else "allow")]
        for source, rules in (("host", self._host), ("user", self._user), ("task", task_rules)):
            matches.extend(
                (source, rule.decision) for rule in rules if rule.matches(tool, environment)
            )
        decision = max((value for _, value in matches), key={"allow": 0, "ask": 1, "deny": 2}.get)
        sources = tuple(dict.fromkeys(source for source, value in matches if value == decision))
        return PermissionVerdict(decision, self._revision, sources)

    def snapshot(self, task_rules: tuple[PermissionRule, ...] = ()) -> dict:
        validate_rules(task_rules)
        return {
            "schema_version": 1,
            "revision": self._revision,
            "rules": {
                source: [asdict(rule) for rule in rules]
                for source, rules in (
                    ("host", self._host),
                    ("user", self._user),
                    ("task", task_rules),
                )
            },
        }


class ApprovalService:
    def __init__(self, handler: ApprovalHandler, events):
        self.handler = handler
        self.events = events

    async def approve(self, request: ApprovalRequest) -> bool:
        self.events.emit("approval.requested", asdict(request), request.step)
        approved = await self.handler.approve(request) is True
        self.events.emit(
            "approval.resolved",
            {"call_id": request.call_id, "approved": approved},
            request.step,
        )
        return approved
