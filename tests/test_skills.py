"""Skill parsing, startup catalogs and boundary checks need no model or tools."""

from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from omniassistant.skills.catalog import SkillCatalog, SkillError, SkillLimits, parse_skill


def skill_file(root, name="style", body="Use concise prose.", *, directory=None, header=None):
    path = root / "skills" / (directory or name) / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{header or f'name: {name}\ndescription: Writing guidance'}\n---\n{body}")
    return path


def test_parses_repository_humanizer_without_executing_metadata():
    path = Path(__file__).resolve().parents[1] / "skills/humanizer/SKILL.md"
    parsed = parse_skill(path.read_bytes(), str(path))
    assert parsed.skill_id == "project:humanizer"
    assert "Rewrite" in parsed.body and parsed.description
    with pytest.raises(FrozenInstanceError):
        parsed.body = "changed"


@pytest.mark.parametrize(
    "raw",
    [
        b"no frontmatter",
        b"---\nname: style\n---\nbody",
        b"---\n[]\n---\nbody",
        b"---\nname: style\nname: other\ndescription: x\n---\nbody",
        b"---\nname: style\ndescription: x\n---\n ",
        b"---\nname: ../escape\ndescription: x\n---\nbody",
        b"---\nname: style\ndescription: [x]\n---\nbody",
        b"---\nname: style\ndescription: &x hi\nmetadata: *x\n---\nbody",
        b"---\nname: style\ndescription: !!python/object/apply:os.system ['false']\n---\nbody",
        b"---\nname: style\ndescription: x\n---\n\xff",
    ],
)
def test_invalid_or_executable_yaml_is_rejected(raw):
    with pytest.raises(SkillError) as caught:
        parse_skill(raw, "SKILL.md")
    assert caught.value.code == "skill_invalid"


def test_catalog_freezes_body_and_verification_detects_disk_change(tmp_path):
    path = skill_file(tmp_path)
    catalog = SkillCatalog.discover(tmp_path)
    before = catalog.select(("style",))[0]
    path.write_text(path.read_text().replace("concise", "verbose"))
    assert catalog.select(("project:style",))[0] is before
    assert "verbose" not in before.body
    with pytest.raises(SkillError, match="changed"):
        catalog.select(("style",), verify=True)
    assert "verbose" in SkillCatalog.discover(tmp_path).select(("style",))[0].body
    assert "body" not in catalog.describe()["skills"][0]


def test_name_collisions_and_selection_limits_are_explicit(tmp_path):
    path = skill_file(tmp_path)
    first = parse_skill(path.read_bytes(), str(path), "project")
    second = parse_skill(path.read_bytes(), str(path), "host")
    catalog = SkillCatalog((first, second), limits=SkillLimits(selected=1))
    with pytest.raises(SkillError) as caught:
        catalog.select(("style",))
    assert caught.value.code == "skill_ambiguous"
    assert catalog.select(("host:style",))[0] == second
    with pytest.raises(SkillError) as caught:
        catalog.select(("project:style", "host:style"))
    assert caught.value.code == "skill_selection_limit"
    with pytest.raises(SkillError):
        SkillCatalog((first, first))
    with pytest.raises(SkillError) as caught:
        SkillCatalog((first,)).select(("style", "project:style"))
    assert caught.value.code == "skill_duplicate_selection"
    skill_file(tmp_path, directory="second")
    discovered = SkillCatalog.discover(tmp_path)
    assert not discovered.describe()["skills"]
    assert ("project:style", "skill_duplicate") in discovered.diagnostics


def test_invalid_entries_have_diagnostics_and_do_not_poison_valid_entries(tmp_path):
    skill_file(tmp_path)
    skill_file(tmp_path, "bad", header="name: bad")
    catalog = SkillCatalog.discover(tmp_path)
    assert len(catalog.describe()["skills"]) == 1
    assert ("bad", "skill_invalid") in catalog.diagnostics
    with pytest.raises(SkillError) as caught:
        catalog.select(("bad",))
    assert caught.value.code == "skill_not_found"


@pytest.mark.parametrize("kind", ["file", "directory", "root"])
def test_symlinks_cannot_load_outside_allowed_root(tmp_path, kind):
    external = tmp_path / "external"
    external.mkdir()
    outside = external / "SKILL.md"
    outside.write_text("---\nname: stolen\ndescription: x\n---\nprivate")
    root = tmp_path / "project"
    root.mkdir()
    if kind == "root":
        (root / "skills").symlink_to(external, target_is_directory=True)
    else:
        (root / "skills").mkdir()
        if kind == "directory":
            (root / "skills/stolen").symlink_to(external, target_is_directory=True)
        else:
            (root / "skills/stolen").mkdir()
            (root / "skills/stolen/SKILL.md").symlink_to(outside)
    catalog = SkillCatalog.discover(root)
    assert not catalog.describe()["skills"] and catalog.diagnostics
    assert "private" not in str(catalog.describe())


def test_file_total_and_entry_limits_never_load_a_partial_catalog(tmp_path):
    path = skill_file(tmp_path)
    too_small = SkillCatalog.discover(tmp_path, limits=SkillLimits(file_bytes=4))
    assert not too_small.describe()["skills"]
    assert too_small.diagnostics[0][1] == "skill_too_large"
    size = path.stat().st_size
    skill_file(tmp_path, "other")
    total = SkillCatalog.discover(tmp_path, limits=SkillLimits(total_bytes=size))
    assert not total.describe()["skills"]
    assert total.diagnostics[0][1] == "skill_catalog_limit"
    entries = SkillCatalog.discover(tmp_path, limits=SkillLimits(entries=1))
    assert not entries.describe()["skills"] and entries.diagnostics


def test_frozen_catalog_does_not_discover_new_entries_until_restart(tmp_path):
    catalog = SkillCatalog.discover(tmp_path)
    skill_file(tmp_path)
    assert not catalog.describe()["skills"]
    with pytest.raises(SkillError):
        catalog.select(("style",))
    assert SkillCatalog.discover(tmp_path).select(("style",))


def test_verification_rejects_a_replaced_ancestor_directory(tmp_path):
    path = skill_file(tmp_path)
    catalog = SkillCatalog.discover(tmp_path)
    external = tmp_path / "external/style"
    external.mkdir(parents=True)
    (external / "SKILL.md").write_bytes(path.read_bytes())
    (tmp_path / "skills").rename(tmp_path / "original-skills")
    (tmp_path / "skills").symlink_to(external.parent, target_is_directory=True)
    with pytest.raises(SkillError) as caught:
        catalog.select(("style",), verify=True)
    assert caught.value.code == "skill_changed"


def test_non_regular_or_broken_skill_files_have_diagnostics(tmp_path):
    import os

    folder = tmp_path / "skills/fifo"
    folder.mkdir(parents=True)
    os.mkfifo(folder / "SKILL.md")
    link = tmp_path / "skills/broken"
    link.mkdir()
    (link / "SKILL.md").symlink_to(tmp_path / "nonexistent")
    catalog = SkillCatalog.discover(tmp_path)
    assert not catalog.describe()["skills"]
    assert {entry for entry, _ in catalog.diagnostics} == {"fifo", "broken"}
