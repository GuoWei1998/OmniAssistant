"""Startup-fixed context providers and immutable per-run source assembly."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from omniassistant.context.instructions import LIMIT, read
from omniassistant.context.prompt_composer import compose_prompt, environment_prompt
from omniassistant.contracts.context import ContextBlock, RunContextSnapshot
from omniassistant.contracts.messages import ToolSchema
from omniassistant.contracts.modes import RunMode
from omniassistant.errors import ContextLimitError, ContextSourceError
from omniassistant.skills import SkillCatalog


class ContextProvider(Protocol):
    def load(self, workspace: Path) -> tuple[ContextBlock, ...]: ...


@dataclass(frozen=True)
class RulesProvider:
    include_global: bool = True

    def load(self, workspace: Path) -> tuple[ContextBlock, ...]:
        paths = []
        if self.include_global:
            paths.append(
                (
                    "global:rules",
                    "global_rules",
                    Path.home() / ".omniassistant/AGENTS.md",
                    "Global AGENTS.md",
                )
            )
        paths.append(
            ("project:rules", "project_rules", workspace / "AGENTS.md", "Workspace AGENTS.md")
        )
        blocks, size = [], 0
        for source_id, kind, path, label in paths:
            if kind == "project_rules" and not path.resolve().is_relative_to(workspace.resolve()):
                continue
            try:
                raw = read(path)
            except OSError:
                raise ContextSourceError("Cannot read an AGENTS.md context source.") from None
            size += len(raw)
            if size > LIMIT:
                raise ContextLimitError("AGENTS.md rules exceed the 32 KiB source limit.")
            if raw:
                blocks.append(
                    ContextBlock.create(
                        source_id, kind, str(path), f"{label}:\n{raw.decode(errors='replace')}"
                    )
                )
        return tuple(blocks)


@dataclass(frozen=True)
class SkillContextProvider:
    catalog: SkillCatalog
    identifiers: tuple[str, ...]
    verify: bool = False

    def load(self, workspace: Path) -> tuple[ContextBlock, ...]:
        return tuple(d.block() for d in self.catalog.select(self.identifiers, verify=self.verify))


@dataclass(frozen=True)
class HostContextProvider:
    environment: str
    mode: RunMode
    tools: tuple[ToolSchema, ...]
    plan_controls: bool = False

    def load(self, workspace: Path) -> tuple[ContextBlock, ...]:
        system = compose_prompt(
            workspace,
            self.environment,
            mode=self.mode,
            plan_controls=self.plan_controls,
            include_environment=False,
        )
        capabilities = {
            "mode": self.mode,
            "environment": self.environment,
            "available_tools": [tool.name for tool in self.tools],
            "network": "isolated" if self.environment == "evaluation" else "unverified",
            "authorization": "host permission checks and required approvals still apply",
        }
        environment = environment_prompt(workspace, self.environment, self.mode)
        environment += "\nCurrent host capabilities (for this request): " + json.dumps(capabilities)
        return (
            ContextBlock.create("host:system", "system", "host", system),
            ContextBlock.create("host:environment", "environment", "host", environment),
        )


@dataclass(frozen=True)
class ContextAssembler:
    providers: tuple[ContextProvider, ...]
    catalog: SkillCatalog

    def assemble(self, workspace: Path, skill_ids=(), *, verify=False) -> RunContextSnapshot:
        blocks = tuple(block for provider in self.providers for block in provider.load(workspace))
        skills = SkillContextProvider(self.catalog, skill_ids, verify).load(workspace)
        return RunContextSnapshot((*blocks, *skills))
