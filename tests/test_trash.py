"""Recoverable trash for prune, uninstall, and conflict resolution.

The contract: removing or overwriting a generated copy keeps the old copy in
the trash; `skill-bridge restore` lists it and puts it back at its original
path. A restore never replaces a copy that is already there unless --force is
passed.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge import cache, cli
from skill_bridge.cli import main
from skill_bridge.config import SkillLocation, SyncProfile
from skill_bridge.conflicts import apply_resolution, find_conflicts
from skill_bridge.models import AgentFormat
from skill_bridge.prune import apply_removals, plan_removals
from skill_bridge.sync import run_prune, run_sync, sync_profile
from skill_bridge.trash import (
    COPY_DIRNAME,
    META_FILENAME,
    TRASH_ENV,
    TrashError,
    find_entry,
    list_trash,
    restore_entries,
    restore_entry,
    snapshot_copy,
    trash_copy,
    trash_root,
)

SKILL = (
    "---\n"
    "name: {name}\n"
    "description: origin copy\n"
    "---\n\n"
    "# Demo\n\n"
    "First paragraph of the body.\n\n"
    "Second paragraph stays.\n\n"
    "Third paragraph of the body.\n"
)

_EARLY = 1_600_000_000_000_000_000
_LATER = _EARLY + 10_000_000_000


def write_skill(root: Path, name: str, *, body: str = "# Demo\n") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} used by the trash tests.\n"
        "---\n\n"
        f"{body}",
        encoding="utf-8",
    )
    return skill_dir


def write_config(tmp_path: Path, source: Path, target: Path) -> Path:
    config = {
        "default_profile": "test",
        "profiles": {
            "test": {
                "source": {"format": "generic", "path": str(source)},
                "targets": [{"format": "hermes", "path": str(target)}],
                "watch": True,
                "validate": True,
            }
        },
    }
    path = tmp_path / "skill-bridge.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path


def _edit(path: Path, old: str, new: str, seen_at: int) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")
    os.utime(path, ns=(seen_at, seen_at))


def conflicted_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A profile where two harnesses hold one skill a merge left conflicted."""
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    origin = tmp_path / "origin"
    source = origin / "demo"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text(SKILL.format(name="demo"), encoding="utf-8")
    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin),
        targets=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
    )
    sync_profile(profile)
    _edit(
        hermes / "demo" / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, Hermes' version.",
        _EARLY,
    )
    _edit(
        hermes / "demo" / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, Hermes' edit.",
        _EARLY,
    )
    _edit(
        claude / "demo" / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, Claude's version.",
        _LATER,
    )
    merge_profile = SyncProfile(
        name="test",
        sources=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
        targets=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
    )
    sync_profile(merge_profile, merge=True)
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "test",
                "profiles": {
                    "test": {
                        "sources": [
                            {"format": "claude-code", "path": str(claude)},
                            {"format": "hermes", "path": str(hermes)},
                        ],
                        "targets": [
                            {"format": "claude-code", "path": str(claude)},
                            {"format": "hermes", "path": str(hermes)},
                        ],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return config, claude, hermes


def test_trash_root_uses_the_env_override_and_the_cache_default(tmp_path, monkeypatch):
    custom = tmp_path / "custom-trash"
    monkeypatch.setenv(TRASH_ENV, str(custom))
    assert trash_root() == custom

    monkeypatch.delenv(TRASH_ENV)
    assert trash_root() == cache.cache_root() / "trash"


def test_prune_moves_a_copy_to_trash_and_restore_puts_it_back(tmp_path):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo", body="# Original\n")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)
    shutil.rmtree(source / "demo")

    outcome = run_prune(config_path=config)

    assert [item.skill_name for item in outcome.removed] == ["demo"]
    assert outcome.removed[0].trash_id
    assert not (target / "demo").exists()
    entries = list_trash()
    assert len(entries) == 1
    entry = entries[0]
    assert entry.id == outcome.removed[0].trash_id
    assert entry.skill_name == "demo"
    assert entry.target_format == "hermes"
    assert entry.action == "prune"
    assert entry.original_path == (target / "demo").resolve()
    assert "deleted or renamed" in entry.reason
    assert (entry.copy_dir / "SKILL.md").is_file()

    restored = restore_entry(entry)

    assert restored == (target / "demo").resolve()
    assert "# Original" in (target / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert list_trash() == []


def test_cli_restore_lists_and_restores_by_id(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)
    shutil.rmtree(source / "demo")

    pruned = CliRunner().invoke(main, ["sync", "--config", str(config), "--prune"])
    assert pruned.exit_code == 0, pruned.output
    assert "kept in the trash" in pruned.output
    assert "skill-bridge restore" in pruned.output
    entry = list_trash()[0]

    listed = CliRunner().invoke(main, ["restore"])
    assert listed.exit_code == 0, listed.output
    assert "Trash:" in listed.output
    assert entry.id in listed.output
    assert "demo (hermes)" in listed.output
    assert "prune" in listed.output
    assert str(target / "demo") in listed.output

    restored = CliRunner().invoke(main, ["restore", entry.id])
    assert restored.exit_code == 0, restored.output
    assert "restored demo (hermes)" in restored.output
    assert "Restored 1 copy(ies)" in restored.output
    assert (target / "demo" / "SKILL.md").is_file()

    empty = CliRunner().invoke(main, ["restore"])
    assert empty.exit_code == 0, empty.output
    assert "Trash is empty." in empty.output


def test_uninstall_moves_to_trash_and_restore_puts_it_back(tmp_path):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)
    native = write_skill(target, "hand-written")

    result = CliRunner().invoke(
        main,
        [
            "uninstall",
            "--harness",
            "hermes",
            "--to-path",
            str(target),
            "--config",
            str(config),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "kept in the trash" in result.output
    assert not (target / "demo").exists()
    assert native.is_dir()
    entries = list_trash()
    assert len(entries) == 1
    assert entries[0].action == "uninstall"
    assert entries[0].skill_name == "demo"

    restore_entry(entries[0])

    assert (target / "demo" / "SKILL.md").is_file()
    assert native.is_dir()
    assert list_trash() == []


def test_conflict_resolution_saves_old_copies_and_restore_force_brings_markers_back(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(cli.console, "width", 400)
    config, claude, hermes = conflicted_project(tmp_path)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--keep", "claude-code"]
    )

    assert result.exit_code == 0, result.output
    assert "kept in the trash" in result.output
    assert "skill-bridge restore" in result.output
    for root in (claude, hermes):
        assert "<<<<<<<" not in (root / "demo" / "SKILL.md").read_text(encoding="utf-8")
    entries = list_trash()
    assert len(entries) == 2
    assert {entry.action for entry in entries} == {"conflict"}
    assert all("kept claude-code" in entry.reason for entry in entries)
    claude_entry = next(
        entry for entry in entries if entry.original_path == (claude / "demo").resolve()
    )

    with pytest.raises(TrashError, match="already exists"):
        restore_entry(claude_entry)
    assert "<<<<<<<" not in (claude / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert len(list_trash()) == 2

    restore_entry(claude_entry, force=True)

    assert "<<<<<<<" in (claude / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert "<<<<<<<" not in (hermes / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert len(list_trash()) == 1


def test_restore_refuses_a_collision_and_force_replaces_the_copy(tmp_path):
    source = tmp_path / "src" / "demo"
    write_skill(source.parent, "demo", body="# Old\n")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    write_skill(source.parent, "demo", body="# New\n")

    with pytest.raises(TrashError, match="already exists"):
        restore_entry(entry)
    assert "# New" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert len(list_trash()) == 1

    restore_entry(entry, force=True)

    assert "# Old" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert list_trash() == []


def test_restore_force_replaces_a_file_at_the_original_path(tmp_path):
    source = tmp_path / "src" / "demo"
    write_skill(source.parent, "demo", body="# Old\n")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    source.write_text("not a directory\n", encoding="utf-8")

    restore_entry(entry, force=True)

    assert source.is_dir()
    assert "# Old" in (source / "SKILL.md").read_text(encoding="utf-8")


def test_restore_all_and_dry_run(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    one = write_skill(tmp_path / "one", "alpha")
    two = write_skill(tmp_path / "two", "beta")
    for path in (one, two):
        trash_copy(
            path,
            target_format=AgentFormat.HERMES,
            reason="created by skill-bridge",
            action="uninstall",
        )
    assert not one.exists()
    assert not two.exists()

    preview = CliRunner().invoke(main, ["restore", "--all", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "would restore alpha" in preview.output
    assert "would restore beta" in preview.output
    assert "Dry run: nothing restored." in preview.output
    assert not one.exists()
    assert len(list_trash()) == 2

    restored = CliRunner().invoke(main, ["restore", "--all"])
    assert restored.exit_code == 0, restored.output
    assert "Restored 2 copy(ies)" in restored.output
    assert one.is_dir()
    assert two.is_dir()
    assert list_trash() == []

    empty = CliRunner().invoke(main, ["restore", "--all"])
    assert empty.exit_code == 0, empty.output
    assert "Trash is empty." in empty.output


def test_restore_finds_an_entry_by_prefix_or_skill_name(tmp_path):
    first = write_skill(tmp_path / "one", "demo")
    second = write_skill(tmp_path / "two", "other")
    first_entry = trash_copy(
        first,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    second_entry = trash_copy(
        second,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )

    assert find_entry(first_entry.id[:-1]).id == first_entry.id
    assert find_entry("demo").id == first_entry.id
    assert find_entry(second_entry.id).id == second_entry.id

    duplicate = write_skill(tmp_path / "three", "demo")
    trash_copy(
        duplicate,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    with pytest.raises(TrashError, match="more than one"):
        find_entry("demo")
    with pytest.raises(TrashError, match="No trash entry matches"):
        find_entry("missing")


def test_restore_rejects_all_with_an_entry_and_reports_unknown_ids(tmp_path):
    source = write_skill(tmp_path / "src", "demo")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )

    both = CliRunner().invoke(main, ["restore", "--all", entry.id])
    assert both.exit_code == 2
    assert "not both" in both.output

    unknown = CliRunner().invoke(main, ["restore", "nope"])
    assert unknown.exit_code == 1
    assert "No trash entry matches" in unknown.output


def test_restore_entries_preflights_duplicate_destinations(tmp_path):
    source = write_skill(tmp_path / "src", "demo")
    first = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="conflict resolution: kept both sides",
        action="conflict",
    )
    second = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="conflict resolution: kept both sides",
        action="conflict",
    )

    with pytest.raises(TrashError, match="More than one trash entry"):
        restore_entries([first, second])
    assert len(list_trash()) == 2


def test_snapshot_copy_leaves_the_original_and_restore_removes_the_entry(tmp_path):
    source = write_skill(tmp_path / "src", "demo", body="# Snapshot\n")
    entry = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="conflict resolution: kept both sides",
        action="conflict",
    )

    assert source.is_dir()
    assert (entry.copy_dir / "SKILL.md").is_file()
    assert entry.action == "conflict"

    restore_entry(entry, force=True)

    assert "# Snapshot" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert list_trash() == []


def test_list_trash_ignores_damaged_entries(tmp_path):
    root = trash_root()
    root.mkdir(parents=True)
    bad_json = root / "bad-json"
    (bad_json / COPY_DIRNAME).mkdir(parents=True)
    (bad_json / META_FILENAME).write_text("{not json", encoding="utf-8")
    missing_copy = root / "missing-copy"
    missing_copy.mkdir()
    (missing_copy / META_FILENAME).write_text(
        json.dumps({"id": "missing-copy", "original-path": str(tmp_path / "x")}),
        encoding="utf-8",
    )
    relative = root / "relative"
    (relative / COPY_DIRNAME).mkdir(parents=True)
    (relative / META_FILENAME).write_text(
        json.dumps({"id": "relative", "original-path": "relative/path"}),
        encoding="utf-8",
    )
    not_a_dir = root / "file.txt"
    not_a_dir.write_text("x", encoding="utf-8")

    assert list_trash() == []


def test_trash_copy_rejects_a_missing_source(tmp_path):
    with pytest.raises(TrashError, match="not a skill directory"):
        trash_copy(
            tmp_path / "missing",
            target_format=AgentFormat.HERMES,
            reason="created by skill-bridge",
            action="uninstall",
        )


def test_apply_removals_keeps_a_copy_when_the_trash_fails(tmp_path, monkeypatch):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)
    shutil.rmtree(source / "demo")
    plan = plan_removals(
        [SkillLocation(format=AgentFormat.HERMES, path=target)], stale_only=True
    )

    def broken(*args, **kwargs):
        raise OSError("trash is not writable")

    monkeypatch.setattr("skill_bridge.prune.trash_copy", broken)

    assert apply_removals(plan.items) == []
    assert (target / "demo" / "SKILL.md").is_file()


def test_conflict_resolution_keeps_copies_when_the_trash_fails(tmp_path, monkeypatch):
    config, claude, hermes = conflicted_project(tmp_path)
    before = [
        (root / "demo" / "SKILL.md").read_text(encoding="utf-8")
        for root in (claude, hermes)
    ]

    def broken(*args, **kwargs):
        raise OSError("trash is not writable")

    monkeypatch.setattr("skill_bridge.conflicts.snapshot_copy", broken)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--keep", "claude-code"]
    )

    assert result.exit_code == 1
    assert "could not save the conflicted copies to the trash" in result.output
    assert [
        (root / "demo" / "SKILL.md").read_text(encoding="utf-8")
        for root in (claude, hermes)
    ] == before
    assert list_trash() == []


def test_restore_listing_keeps_brackets_in_a_skill_name(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = write_skill(tmp_path / "src", "demo [draft]")
    trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )

    result = CliRunner().invoke(main, ["restore"])

    assert result.exit_code == 0, result.output
    assert "demo [draft]" in result.output


def test_apply_resolution_directly_saves_a_snapshot(tmp_path):
    _config, claude, hermes = conflicted_project(tmp_path)
    copies = find_conflicts(
        [
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ]
    )

    resolved = apply_resolution(copies, keep="hermes")

    assert len(resolved) == 2
    assert len(list_trash()) == 2
    assert all(entry.action == "conflict" for entry in list_trash())
