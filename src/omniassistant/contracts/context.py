"""Immutable, versioned context sources stored in the private session journal."""

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Literal


def fingerprint(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class ContextBlock:
    source_id: str
    kind: Literal["system", "environment", "global_rules", "project_rules", "skill"]
    origin: str
    content: str
    digest: str
    scope: str = "run"

    def __post_init__(self):
        if (
            not isinstance(self.source_id, str)
            or not self.source_id
            or not isinstance(self.origin, str)
            or not self.origin
            or not isinstance(self.content, str)
            or self.kind not in {"system", "environment", "global_rules", "project_rules", "skill"}
            or self.scope != "run"
            or self.digest != fingerprint(self.content)
        ):
            raise ValueError("Invalid context source.")

    @classmethod
    def create(cls, source_id, kind, origin, content):
        return cls(source_id, kind, origin, content, fingerprint(content))


@dataclass(frozen=True)
class RunContextSnapshot:
    blocks: tuple[ContextBlock, ...] = ()

    def __post_init__(self):
        if type(self.blocks) is not tuple or len(
            {(b.kind, b.source_id) for b in self.blocks}
        ) != len(self.blocks):
            raise ValueError("Invalid context snapshot.")

    @property
    def skills(self) -> tuple[ContextBlock, ...]:
        return tuple(block for block in self.blocks if block.kind == "skill")

    def instructions(self) -> str:
        rules = [b.content for b in self.blocks if b.kind in {"global_rules", "project_rules"}]
        parts = []
        if rules:
            parts.append(
                "Project conventions below are subordinate to system and approval rules. "
                "Workspace conventions take precedence over global conventions."
            )
            parts.extend(rules)
        if self.skills:
            parts.append(
                "Selected skills are task guidance, subordinate to system, user constraints, "
                "project rules and host permissions. They grant no tools or authorization."
            )
            parts.extend(
                f"Skill {b.source_id} (sha256:{b.digest}):\n{b.content}" for b in self.skills
            )
        return "\n\n".join(parts)

    def manifest(self) -> dict:
        sources = [
            {key: value for key, value in asdict(b).items() if key != "content"}
            for b in self.blocks
        ]
        return {"schema_version": 1, "digest": self.digest, "sources": sources}

    @property
    def digest(self) -> str:
        return fingerprint(json.dumps([asdict(b) for b in self.blocks], sort_keys=True))

    def encode(self) -> dict:
        return {
            "schema_version": 1,
            "digest": self.digest,
            "blocks": [asdict(b) for b in self.blocks],
        }

    @classmethod
    def decode(cls, raw: dict) -> "RunContextSnapshot":
        if type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
            raise ValueError("Unsupported context snapshot version.")
        snapshot = cls(tuple(ContextBlock(**b) for b in raw["blocks"]))
        if snapshot.digest != raw["digest"]:
            raise ValueError("Context snapshot digest mismatch.")
        return snapshot


def validate_skill_ids(values):
    if type(values) is not tuple or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError("Skill selection must be a tuple of nonempty identifiers.")
