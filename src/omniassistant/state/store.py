"""Observable run projection. Session history and resource handles live elsewhere."""

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class RunView:
    revision: int = 0
    run_id: str | None = None
    status: str = "idle"
    step: int = 0


class StateStore:
    def __init__(self):
        self._view = RunView()
        self._listeners: list[Callable[[RunView], None]] = []

    def select(self, selector):
        return selector(self._view)

    def subscribe(self, listener):
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def dispatch(self, event: dict, expected_revision: int | None = None):
        current = self._view
        if expected_revision is not None and current.revision != expected_revision:
            raise ValueError("State revision has changed.")
        match event["type"]:
            case "run.started":
                status, step = "running", 0
            case "step.started":
                status, step = "running", event["step_id"]
            case "run.finished":
                status, step = event["data"]["status"], current.step
            case _:
                return
        self._view = RunView(current.revision + 1, event["run_id"], status, step)
        for listener in tuple(self._listeners):
            try:
                listener(self._view)
            except Exception:
                continue
