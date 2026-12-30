"""One request ledger for a root Run. Child summaries never add usage a second time."""

from dataclasses import asdict, dataclass
from uuid import uuid4

from omniassistant.context.budget import estimate, message_size
from omniassistant.contracts.messages import Usage
from omniassistant.errors import ModelError


@dataclass
class RequestCharge:
    run_id: str
    reserved: int
    usage: Usage | None = None
    settled: bool = False


class RunBudget:
    def __init__(self, limits):
        self.limits = limits
        self._charges = {}

    def reserve(self, run_id, request):
        tokens = sum(message_size(m) for m in request.messages)
        tokens += sum(estimate(asdict(t)) for t in request.tools) + request.max_output_tokens
        if len(self._charges) >= self.limits.max_requests:
            raise ModelError("task_budget", "The root task model request limit was reached.")
        if self.committed + tokens > self.limits.max_tokens:
            raise ModelError("task_budget", "The root task token budget cannot fit this request.")
        key = uuid4().hex
        self._charges[key] = RequestCharge(run_id, tokens)
        return key

    def settle(self, key, usage=None, *, sent=True):
        charge = self._charges[key]
        if charge.settled:
            return
        charge.settled = True
        if not sent:
            charge.usage = Usage(0, 0, 0)
        elif isinstance(usage, Usage):
            charge.usage = Usage(
                *(
                    value if type(value) is int and value >= 0 else None
                    for value in (usage.input, usage.output, usage.cache_hit)
                )
            )

    @property
    def committed(self):
        return sum(self.cost(c) for c in self._charges.values())

    @staticmethod
    def cost(charge):
        usage = charge.usage
        if usage is not None and usage.input is not None and usage.output is not None:
            return usage.input + usage.output
        return charge.reserved  # Unknown consumption is not refunded.

    def usage(self, run_id=None):
        total = Usage(0, 0, 0)
        for charge in self._charges.values():
            if run_id is None or charge.run_id == run_id:
                total = total.plus(charge.usage or Usage())
        return total

    def report(self, run_id, *, root=True):
        charges = tuple(c for c in self._charges.values() if root or c.run_id == run_id)
        return {
            "requests": len(charges),
            "own": asdict(self.usage(run_id)),
            "complete": all(
                c.settled
                and c.usage is not None
                and c.usage.input is not None
                and c.usage.output is not None
                for c in charges
            ),
            "reserved_or_reported_tokens": sum(self.cost(c) for c in charges),
        }
