"""Build request snapshots without silently discarding conversation history."""

import copy
from dataclasses import asdict, replace
from pathlib import Path

from omniassistant.context import compaction, pruning
from omniassistant.context.budget import Budget, estimate, message_size, tail_start
from omniassistant.context.providers import HostContextProvider
from omniassistant.contracts.context import ContextBlock, RunContextSnapshot
from omniassistant.contracts.hooks import HookContext
from omniassistant.contracts.messages import Message, ModelRequest
from omniassistant.contracts.modes import RunMode, validate_mode
from omniassistant.errors import ContextLimitError, ModelError
from omniassistant.sessions.transcript import Session


class ContextManager:
    def __init__(
        self,
        workspace: Path,
        context_window: int,
        *,
        environment: str = "local",
        session: Session | None = None,
        mode: RunMode = "execute",
        snapshot: RunContextSnapshot | None = None,
        role_instructions: str = "",
    ):
        validate_mode(mode)
        self.session = session or Session(workspace)
        self.workspace = workspace
        self.context_window = context_window
        self.environment = environment
        self.mode = mode
        self.plan_controls = False
        self.snapshot = snapshot
        self.hooks = None
        self.role_instructions = role_instructions

    async def notify_compaction(self, event, data):
        if self.hooks is not None:
            await self.hooks.invoke(
                HookContext(
                    event,
                    self.session.session_id,
                    self.hooks.events.run_id,
                    self.mode,
                    self.environment,
                    data=data,
                )
            )

    def runtime_blocks(self, tools=()) -> tuple[ContextBlock, ...]:
        blocks = HostContextProvider(
            self.environment, self.mode, tuple(tools), self.plan_controls
        ).load(self.workspace)
        if self.role_instructions:
            blocks = (
                *blocks,
                ContextBlock.create("host:agent-role", "system", "host", self.role_instructions),
            )
        return blocks

    def prompt(self, tools=()) -> str:
        return "\n".join(block.content for block in self.runtime_blocks(tools))

    def snapshot_with_runtime(self, tools=()) -> RunContextSnapshot:
        fixed = self.snapshot.blocks if self.snapshot else ()
        return RunContextSnapshot((*self.runtime_blocks(tools), *fixed))

    def instructions(self):
        return (
            self.snapshot.instructions()
            if self.snapshot is not None
            else self.session.instructions or ""
        )

    def request(self, history, tools, config):
        system = Message("system", self.prompt(tools) + "\n" + self.instructions())
        return ModelRequest(config.model, (system, *history), tools, config.max_output_tokens)

    def report(self, history, tools, config):
        budget = Budget.for_request(self.context_window, config)
        parts = {
            "system": message_size(Message("system", self.prompt(tools))),
            "instructions": estimate(self.instructions()) if self.instructions() else 0,
            "tools": sum(estimate(asdict(tool)) for tool in tools),
            "summary": 0,
            "history": 0,
        }
        for message in history:
            key = "summary" if "originals" in message.provider_state else "history"
            parts[key] += message_size(message)
        raw = sum(parts.values())
        usage = self.session.last_usage
        correction = 0
        if usage.input is not None and self.session.last_estimate is not None:
            correction = max(-raw, usage.input - self.session.last_estimate)
        return dict(
            **parts,
            calibration=correction,
            total=raw + correction,
            **asdict(budget),
            sources=[
                {
                    "id": block.source_id,
                    "kind": block.kind,
                    "digest": block.digest,
                    "estimated_tokens": estimate(block.content),
                }
                for block in self.snapshot_with_runtime(tools).blocks
            ],
            skills=[block.source_id for block in self.snapshot.skills] if self.snapshot else [],
            cache_hit_rate=(
                usage.cache_hit / usage.input
                if usage.input and usage.cache_hit is not None
                else None
            ),
        )

    def check_fixed(self, tools, config):
        fixed = message_size(Message("system", self.prompt(tools) + "\n" + self.instructions()))
        fixed += sum(estimate(asdict(tool)) for tool in tools)
        if fixed > Budget.for_request(self.context_window, config).hard:
            raise ContextLimitError("Fixed context and selected Skills exceed the input budget.")

    def build(self, history, tools, config):
        self.check_fixed(tools, config)
        report = self.report(history, tools, config)
        if report["total"] > report["hard"]:
            raise ContextLimitError(
                f"Context needs {report['total']} tokens, hard limit {report['hard']}. "
                f"History={report['history']}, summary={report['summary']}, "
                f"tools={report['tools']}, "
                f"system={report['system']}, instructions={report['instructions']}."
            )
        return copy.deepcopy(self.request(history, tools, config))

    async def fit(
        self, history, tools, config, complete, record, emit, *, reason="threshold", focus=""
    ):
        """Apply journaled edits in order. complete also accounts for summary usage."""
        self.check_fixed(tools, config)
        report = self.report(history, tools, config)
        before = report["total"]
        limit = min(report["trigger"], report["hard"])
        if reason == "threshold" and (not config.auto_compact or before <= limit):
            return False
        cut = tail_start(history, report["retain"])
        changes = pruning.replacements(history, cut)
        if changes:
            record("prune", replacements={str(i): asdict(m) for i, m in changes.items()})
            for i, m in changes.items():
                history[i] = m
            after = self.report(history, tools, config)["total"]
            emit(
                "context.pruned",
                dict(before=before, after=after, targets=list(changes), reason=reason),
            )
            before = after
            if reason == "threshold" and after <= limit:
                return True
        if not cut and reason in {"manual", "overflow"}:
            # In a short session preserve the last complete group when possible.
            cut = tail_start(history, 1)
            if not cut and reason == "manual":
                cut = len(history)
        response = None
        try:
            if not cut:
                raise ValueError("No compressible prefix.")
            prefix = history[:cut]
            prompt = compaction.instruction(focus)
            inputs = [*prefix, prompt]
            # Smaller configured windows may have less than 8K available for the summary.
            room = report["window"] - 1024 - self.report(inputs, tools, config)["total"]
            if room <= 0:
                raise ValueError("Summary input too large.")
            request = self.request(inputs, tools, config)
            actual_estimate = sum(message_size(message) for message in request.messages)
            actual_estimate += sum(estimate(asdict(tool)) for tool in tools)
            room = min(room, report["window"] - 1024 - actual_estimate)
            if room <= 0:
                raise ValueError("Summary input too large.")
            request = replace(request, max_output_tokens=min(8192, room))
            await self.notify_compaction(
                "before_compact", {"reason": reason, "count": cut, "before": before}
            )
            response = await complete(request)
            if response.finish_reason != "stop" or response.message.tool_calls:
                raise ValueError("Incomplete summary or unexpected tool calls.")
            summary = compaction.make_summary(response.message.content, prefix)
            if reason != "manual" and message_size(summary) >= sum(map(message_size, prefix)):
                raise ValueError("Summary would increase context usage.")
        except (ModelError, ValueError) as error:
            emit(
                "context.compact_failed",
                dict(
                    reason=reason,
                    error=str(error),
                    before=before,
                    after=before,
                    count=cut,
                    usage=asdict(response.usage) if response else None,
                ),
            )
            if reason == "manual":
                raise ModelError("compact_failed", str(error)) from error
            return bool(changes)
        record("compact", count=cut, summary=asdict(summary))
        history[:cut] = [summary]
        self.session.last_estimate = None
        emit(
            "context.compacted",
            dict(
                reason=reason,
                count=cut,
                before=before,
                after=self.report(history, tools, config)["total"],
                usage=asdict(response.usage),
            ),
        )
        await self.notify_compaction(
            "after_compact",
            {
                "reason": reason,
                "count": cut,
                "before": before,
                "after": self.report(history, tools, config)["total"],
            },
        )
        return True

    async def complete_step(self, history, tools, config, complete, record, emit):
        """Fit the ordinary request and allow one context-overflow recovery."""
        await self.fit(history, tools, config, complete, record, emit)
        try:
            response = await complete(self.build(history, tools, config))
        except ModelError as error:
            if error.code != "context_budget" or not config.auto_compact:
                raise
            if not await self.fit(
                history, tools, config, complete, record, emit, reason="overflow"
            ):
                raise
            response = await complete(self.build(history, tools, config))

        report = self.report(history, tools, config)
        self.session.last_estimate = report["total"] - report["calibration"]
        self.session.last_usage = response.usage
        return response
