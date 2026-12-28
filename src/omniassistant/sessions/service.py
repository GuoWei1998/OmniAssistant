"""Commit transcript transitions under the repository's single-writer lease."""

from dataclasses import asdict
from typing import BinaryIO, Protocol

from omniassistant.contracts.messages import Message
from omniassistant.contracts.modes import RunMode, validate_mode
from omniassistant.plans import PlanService
from omniassistant.sessions.transcript import Session

INTERRUPTED = "上次执行异常中断，工作区可能已被修改，请先检查状态。"


class SessionRepository(Protocol):
    def acquire(self, session: Session) -> BinaryIO: ...
    def append(self, session_id: str, kind: str, **fields) -> None: ...


class SessionWrite:
    def __init__(self, repository: SessionRepository, session: Session):
        self.repository = repository
        self.session = session
        self.lease = repository.acquire(session)

    def record(self, kind, **fields):
        self.repository.append(self.session.session_id, kind, **fields)

    def start(
        self,
        run_id: str,
        model: str,
        task: str | None,
        *,
        configuration: dict | None = None,
        mode: RunMode = "execute",
        context_snapshot: dict | None = None,
    ) -> list[Message]:
        validate_mode(mode)
        session = self.session
        PlanService.supersede(session, self)
        additions = [Message("user", INTERRUPTED)] if session.interrupted else []
        if task is not None:
            additions.append(Message("user", task))
        initial = [] if session.journal_size else session.history
        self.record(
            "started",
            run_id=run_id,
            model=model,
            mode=mode,
            **({"context_snapshot": context_snapshot} if context_snapshot is not None else {}),
            **({"configuration": configuration} if configuration is not None else {}),
            messages=[asdict(message) for message in [*initial, *additions]],
        )
        session.model = model
        session.run_sequence += 1
        session.last_mode = mode
        session.interrupted = False
        session.history.extend(additions)
        return session.history

    def change_mode(self, state):
        self.record("mode_changed", state=asdict(state))
        self.session.control_state = state

    def finish(self, run_id: str):
        self.record("finished", run_id=run_id, last_usage=asdict(self.session.last_usage))

    def close(self):
        try:
            self.session.journal_size = self.lease.seek(0, 2)
        finally:
            self.lease.close()
