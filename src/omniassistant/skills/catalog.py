"""Bounded discovery and frozen Skill definitions; no scripts or dynamic imports."""

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

import yaml
from yaml.tokens import AliasToken, AnchorToken

from omniassistant.contracts.context import ContextBlock, fingerprint, validate_skill_ids


class SkillError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SkillLimits:
    file_bytes: int = 64 * 1024
    total_bytes: int = 1024 * 1024
    entries: int = 128
    selected: int = 8

    def __post_init__(self):
        if any(type(v) is not int or v < 1 for v in vars(self).values()):
            raise ValueError("Skill limits must be positive integers.")


@dataclass(frozen=True)
class SkillDefinition:
    skill_id: str
    name: str
    description: str
    origin: str
    body: str
    file_digest: str

    def block(self) -> ContextBlock:
        # Include the whole-file version so metadata changes also invalidate plans.
        return ContextBlock.create(
            self.skill_id,
            "skill",
            self.origin,
            f"Definition version: {self.file_digest}\n{self.body}",
        )


class _MetadataLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node):
    pairs = loader.construct_pairs(node)
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("Duplicate metadata key.")
    return dict(pairs)


_MetadataLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def parse_skill(raw: bytes, origin: str, namespace: str = "project") -> SkillDefinition:
    try:
        text = raw.decode("utf-8")
        lines = text.splitlines(keepends=True)
        if not lines or lines[0].strip() != "---":
            raise ValueError()
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
        header, body = "".join(lines[1:end]), "".join(lines[end + 1 :])
        if any(isinstance(token, (AliasToken, AnchorToken)) for token in yaml.scan(header)):
            raise ValueError()
        metadata = yaml.load(header, Loader=_MetadataLoader)
        if not isinstance(metadata, dict):
            raise ValueError()
        name, description = metadata.get("name"), metadata.get("description")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name)
            or not isinstance(description, str)
            or not description.strip()
            or len(description) > 2048
            or not body.strip()
        ):
            raise ValueError()
    except (ValueError, TypeError, StopIteration, yaml.YAMLError, RecursionError):
        raise SkillError("skill_invalid", "Invalid SKILL.md metadata or body.") from None
    return SkillDefinition(
        f"{namespace}:{name}", name, description.strip(), origin, body, fingerprint(text)
    )


def _read(path: Path, root: Path, limit: int) -> bytes:
    if (
        path.is_symlink()
        or path.parent.is_symlink()
        or root.is_symlink()
        or any(parent.is_symlink() for parent in path.parents)
        or not path.resolve().is_relative_to(root.resolve())
    ):
        raise SkillError("skill_path_denied", "Skill path is outside its allowed root.")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise SkillError("skill_path_denied", "Skill must be a regular file.")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise SkillError("skill_too_large", "Skill exceeds its file size limit.")
    return raw


class SkillCatalog:
    def __init__(self, definitions=(), diagnostics=(), *, limits=SkillLimits()):
        records = {}
        for definition in definitions:
            if definition.skill_id in records:
                raise SkillError("skill_duplicate", "Duplicate Skill identifier.")
            records[definition.skill_id] = definition
        self._definitions = MappingProxyType(records)
        self.diagnostics = tuple(diagnostics)
        self.limits = limits

    @classmethod
    def discover(cls, workspace: Path, *, limits=SkillLimits()):
        workspace = workspace.resolve()
        root = workspace / "skills"
        if not root.exists() and not root.is_symlink():
            return cls(limits=limits)
        if root.is_symlink() or not root.resolve().is_relative_to(workspace.resolve()):
            return cls(diagnostics=(("skills", "skill_path_denied"),), limits=limits)
        definitions, diagnostics, used = [], [], 0
        try:
            children = []
            for child in root.iterdir():
                children.append(child)
                if len(children) > limits.entries:
                    raise SkillError("skill_catalog_limit", "Too many Skill entries.")
            for child in sorted(children):
                path = child / "SKILL.md"
                try:
                    if child.is_symlink():
                        raise SkillError("skill_path_denied", "Skill directory is a link.")
                    if not child.is_dir() or (not path.exists() and not path.is_symlink()):
                        continue
                    raw = _read(path, root, limits.file_bytes)
                    used += len(raw)
                    if used > limits.total_bytes:
                        raise SkillError("skill_catalog_limit", "Skill catalog exceeds size limit.")
                    definition = parse_skill(raw, str(path.resolve()))
                    definitions.append(definition)
                except (SkillError, OSError) as error:
                    if getattr(error, "code", None) == "skill_catalog_limit":
                        raise
                    diagnostics.append((child.name, getattr(error, "code", "skill_unavailable")))
        except (SkillError, OSError) as error:
            return cls(
                diagnostics=(("skills", getattr(error, "code", "skill_unavailable")),),
                limits=limits,
            )
        # A collision makes every entry with that ID unavailable, never first/last wins.
        counts = {}
        for d in definitions:
            counts[d.skill_id] = counts.get(d.skill_id, 0) + 1
        diagnostics.extend((key, "skill_duplicate") for key, count in counts.items() if count > 1)
        return cls((d for d in definitions if counts[d.skill_id] == 1), diagnostics, limits=limits)

    def describe(self):
        return {
            "skills": [
                {
                    "id": d.skill_id,
                    "name": d.name,
                    "description": d.description,
                    "version": d.file_digest,
                }
                for d in self._definitions.values()
            ],
            "diagnostics": [{"entry": name, "code": code} for name, code in self.diagnostics],
        }

    def select(self, identifiers: tuple[str, ...], *, verify: bool = False):
        validate_skill_ids(identifiers)
        if len(identifiers) > self.limits.selected:
            raise SkillError("skill_selection_limit", "Too many selected Skills.")
        selected = []
        for name in identifiers:
            matches = [d for d in self._definitions.values() if name in (d.skill_id, d.name)]
            if len(matches) != 1:
                code = "skill_ambiguous" if matches else "skill_not_found"
                raise SkillError(code, f"Skill is unavailable or ambiguous: {name}.")
            definition = matches[0]
            if definition.skill_id in {d.skill_id for d in selected}:
                raise SkillError("skill_duplicate_selection", "Skill selected more than once.")
            if verify:
                try:
                    raw = _read(
                        Path(definition.origin),
                        Path(definition.origin).parent,
                        self.limits.file_bytes,
                    )
                    if fingerprint(raw.decode("utf-8")) != definition.file_digest:
                        raise ValueError()
                except (OSError, ValueError):
                    raise SkillError(
                        "skill_changed", "Selected Skill source has changed."
                    ) from None
            selected.append(definition)
        return tuple(selected)
