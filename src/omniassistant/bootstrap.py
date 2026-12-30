"""Assemble concrete persistence and tracing with the shared query engine."""

from omniassistant.infrastructure.persistence.journal import JournalRepository
from omniassistant.infrastructure.trace.jsonl import JsonlEventSink
from omniassistant.runtime.query_engine import QueryEngine
from omniassistant.services.workspace.local import LocalWorkspace


def build_engine(
    provider,
    registry,
    approval,
    *,
    sink_factory=JsonlEventSink,
    execution_factory=None,
    task_limits=None,
    agent_runner=None,
    **options,
):
    if task_limits is not None:
        from omniassistant.tasks.runner import LocalAgentRunner
        from omniassistant.tasks.tool import DelegateAnalysis

        registry.register(DelegateAnalysis())
        agent_runner = agent_runner or LocalAgentRunner(provider, JournalRepository, sink_factory)
    return QueryEngine(
        provider,
        registry,
        approval,
        repository_factory=JournalRepository,
        sink_factory=sink_factory,
        execution_factory=execution_factory
        or (lambda session, events: LocalWorkspace(session.workspace)),
        task_limits=task_limits,
        agent_runner=agent_runner,
        **options,
    )
