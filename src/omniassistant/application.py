"""Route typed execution intents from hosts into one runtime."""

from omniassistant.contracts.requests import CompactIntent, ConfirmPlanIntent, TaskIntent
from omniassistant.contracts.runs import RunResult
from omniassistant.runtime.query_engine import QueryEngine
from omniassistant.sessions.transcript import Session


async def execute(
    engine: QueryEngine, session: Session, intent: TaskIntent | CompactIntent | ConfirmPlanIntent
) -> RunResult:
    if isinstance(intent, CompactIntent):
        return await engine.compact(session, intent)
    if isinstance(intent, ConfirmPlanIntent):
        return await engine.confirm_plan(session, intent)
    return await engine.submit(session, intent)
