"""Narrow service boundary used by command handlers, with a runtime adapter."""

from dataclasses import asdict
from typing import TYPE_CHECKING, Protocol

from omniassistant.contracts.modes import RunMode, tool_available
from omniassistant.contracts.plans import PlanRef, PlanVersion
from omniassistant.contracts.runs import RunConfig
from omniassistant.sessions.transcript import Session

if TYPE_CHECKING:
    from omniassistant.runtime.query_engine import QueryEngine


def public_plan(plan: PlanVersion, *, include_text: bool = True) -> dict:
    """Expose reviewable fields, keeping dependency paths and fingerprints private."""
    names = ["plan_id", "version", "status", "reason", "execution_run_id"]
    if include_text:
        names.append("text")
    return {name: getattr(plan, name) for name in names}


class CommandServices(Protocol):
    @property
    def running(self) -> bool: ...

    def status(self) -> dict: ...

    def skills(self) -> dict: ...

    def mcp(self) -> dict: ...

    def permissions(self, mode: RunMode) -> dict: ...

    def context_usage(
        self, session: Session, config: RunConfig, environment: str, mode: RunMode, *, skills=()
    ) -> dict: ...

    def set_mode(self, session: Session, mode: RunMode): ...

    def get_plan(self, session: Session, ref: PlanRef | None = None) -> PlanVersion: ...

    def revise_plan(self, session: Session, ref: PlanRef, text: str) -> PlanVersion: ...

    def reject_plan(self, session: Session, ref: PlanRef) -> PlanVersion: ...


class RuntimeCommandServices:
    def __init__(self, runtime: "QueryEngine"):
        self._runtime = runtime

    @property
    def running(self) -> bool:
        return self._runtime.state.select(lambda view: view.status == "running")

    def mcp(self) -> dict:
        return {"tools": self._runtime.registry.sources()}

    def skills(self) -> dict:
        return self._runtime.skill_catalog.describe()

    def status(self) -> dict:
        return self._runtime.state.select(asdict)

    def permissions(self, mode: RunMode) -> dict:
        return self._runtime.permissions.snapshot(mode=mode)

    def context_usage(self, session, config, environment, mode, *, skills=()) -> dict:
        context = self._runtime.context(session, config, environment, mode=mode, skills=skills)
        tools = tuple(
            tool for tool in self._runtime.registry.schemas() if tool_available(mode, tool.name)
        )
        return context.report(session.history, tools, config)

    def set_mode(self, session, mode):
        return self._runtime.set_mode(session, mode)

    def get_plan(self, session, ref=None):
        return self._runtime.get_plan(session, ref)

    def revise_plan(self, session, ref, text):
        return self._runtime.revise_plan(session, ref, text)

    def reject_plan(self, session, ref):
        return self._runtime.reject_plan(session, ref)
