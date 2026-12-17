"""Route typed execution intents from hosts into one runtime."""

from omniassistant.contracts.requests import CompactIntent, TaskIntent
from omniassistant.contracts.runs import RunResult
from omniassistant.runtime.query_engine import QueryEngine
from omniassistant.sessions.transcript import Session


async def execute(
    engine: QueryEngine, session: Session, intent: TaskIntent | CompactIntent
) -> RunResult:
    if isinstance(intent, CompactIntent):
        return await engine.compact(session, intent)
    return await engine.submit(session, intent)
