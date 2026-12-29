"""Versioned plans and the read evidence on which confirmation depends."""

from dataclasses import dataclass
from typing import Literal

from omniassistant.contracts.context import validate_skill_ids


def is_digest(value):
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


@dataclass(frozen=True)
class PlanRef:
    plan_id: str
    version: int

    def __post_init__(self):
        if (
            not isinstance(self.plan_id, str)
            or not self.plan_id
            or type(self.version) is not int
            or self.version < 1
        ):
            raise ValueError("Expected a plan ID and a positive version.")


@dataclass(frozen=True)
class PlanInputs:
    workspace: str
    reads: tuple[tuple[str, str], ...] = ()
    listings: tuple[tuple[str, tuple[str, ...]], ...] = ()
    existence: tuple[tuple[str, bool], ...] = ()
    error: str | None = None
    excluded: tuple[tuple[str, int, str], ...] = ()

    def __post_init__(self):
        if not is_digest(self.workspace) or (
            not self.reads and not self.listings and not self.existence and not self.error
        ):
            raise ValueError("Incomplete plan input evidence.")
        if (
            type(self.excluded) is not tuple
            or len(self.excluded) > 4096
            or any(
                type(item) is not tuple
                or len(item) != 3
                or not isinstance(item[0], str)
                or type(item[1]) is not int
                or item[1] <= 0
                or item[2] not in {"file_too_large", "path_denied", "not_regular"}
                for item in self.excluded
            )
        ):
            raise ValueError("Invalid search exclusion evidence.")
        for entries in (self.reads, self.listings, self.existence):
            if type(entries) is not tuple or len(entries) > 4096:
                raise ValueError("Invalid plan input evidence.")
            if any(
                type(pair) is not tuple
                or len(pair) != 2
                or not isinstance(pair[0], str)
                or not pair[0]
                for pair in entries
            ):
                raise ValueError("Invalid plan input evidence.")
            if len({path for path, _ in entries}) != len(entries):
                raise ValueError("Duplicate plan input evidence.")
        if any(not is_digest(value) for _, value in self.reads):
            raise ValueError("Invalid plan file digest.")
        if any(
            type(names) is not tuple or any(not isinstance(name, str) for name in names)
            for _, names in self.listings
        ):
            raise ValueError("Invalid plan listing.")
        if any(type(value) is not bool for _, value in self.existence):
            raise ValueError("Invalid plan existence evidence.")


@dataclass(frozen=True)
class PlanVersion:
    plan_id: str
    version: int
    source_run_id: str
    owner_id: str
    text: str
    inputs: PlanInputs
    context_revision: int
    instructions: str
    configuration: str
    permissions: str
    context_digest: str
    status: Literal["pending", "approved", "rejected", "invalidated"] = "pending"
    reason: str | None = None
    execution_run_id: str | None = None
    execution_revision: int | None = None
    skills: tuple[str, ...] = ()
    hooks: str | None = None

    def __post_init__(self):
        PlanRef(self.plan_id, self.version)
        validate_skill_ids(self.skills)
        if (
            not isinstance(self.text, str)
            or not self.text.strip()
            or len(self.text.encode()) > 128 * 1024
            or not isinstance(self.inputs, PlanInputs)
            or type(self.context_revision) is not int
            or self.context_revision < 1
            or not all(
                is_digest(value)
                for value in (
                    self.instructions,
                    self.configuration,
                    self.permissions,
                    self.context_digest,
                )
            )
            or self.status not in ("pending", "approved", "rejected", "invalidated")
            or not isinstance(self.owner_id, str)
            or not self.owner_id
            or not isinstance(self.source_run_id, str)
            or not self.source_run_id
            or (
                self.execution_revision is not None
                and (
                    type(self.execution_revision) is not int
                    or self.execution_revision < 1
                    or self.execution_run_id is None
                )
            )
            or (self.status == "approved" and not self.execution_run_id)
            or (self.hooks is not None and not is_digest(self.hooks))
            or (self.status in ("pending", "rejected") and self.execution_run_id is not None)
        ):
            raise ValueError("Invalid plan version.")

    @property
    def ref(self) -> PlanRef:
        return PlanRef(self.plan_id, self.version)


def decode_plan(raw: dict) -> PlanVersion:
    if type(raw.get("skills", ())) not in (list, tuple):
        raise ValueError("Invalid saved Skill selection.")
    inputs = raw["inputs"]
    plan = PlanVersion(
        **{
            **raw,
            "skills": tuple(raw.get("skills", ())),
            "inputs": PlanInputs(
                workspace=inputs["workspace"],
                reads=tuple(tuple(pair) for pair in inputs["reads"]),
                listings=tuple((path, tuple(names)) for path, names in inputs["listings"]),
                existence=tuple(tuple(pair) for pair in inputs["existence"]),
                error=inputs["error"],
                excluded=tuple(tuple(item) for item in inputs.get("excluded", [])),
            ),
        }
    )
    PlanRef(plan.plan_id, plan.version)
    if (
        plan.status not in ("pending", "approved", "rejected", "invalidated")
        or not plan.text.strip()
    ):
        raise ValueError("Invalid plan record.")
    return plan
