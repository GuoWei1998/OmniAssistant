"""Assemble concrete persistence and tracing with the shared query engine."""

from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.infrastructure.trace.jsonl import JsonlEventSink
from omniassistant.runtime.query_engine import QueryEngine
from omniassistant.services.workspace.local import LocalWorkspace


def build_engine(
    provider, registry, approval, *, sink_factory=JsonlEventSink, execution_factory=None, **options
):
    return QueryEngine(
        provider,
        registry,
        approval,
        repository_factory=JournalRepository,
        sink_factory=sink_factory,
        execution_factory=execution_factory
        or (lambda session, events: LocalWorkspace(session.workspace)),
        **options,
    )
