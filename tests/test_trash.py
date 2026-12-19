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
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge import cache, cli, trash
from skill_bridge.cli import main
from skill_bridge.config import SkillLocation, SyncProfile, load_config
from skill_bridge.conflicts import apply_resolution, find_conflicts
from skill_bridge.locking import lock_path
from skill_bridge.models import AgentFormat
from skill_bridge.prune import apply_removals, plan_removals
from skill_bridge.sync import run_prune, run_sync, sync_profile
from skill_bridge.trash import (
    COPY_DIRNAME,
    INTENT_FILENAME,
    MAX_BYTES,
    META_FILENAME,
    TRASH_ENV,
    TRASH_MAX_AGE_ENV,
    TRASH_MAX_BYTES_ENV,
    TRASH_MAX_ENTRIES_ENV,
    TrashError,
    empty_trash,
    find_entry,
    list_trash,
    parse_age,
    parse_size,
    prune_trash,
    restore_entries,
    restore_entry,
    snapshot_copy,
    snapshot_file,
    trash_copy,
    trash_entry_size,
    trash_lock_path,
    trash_max_age,
    trash_max_bytes,
    trash_max_entries,
    trash_root,
    trash_size,
    undo_last,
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


def write_skill(
    root: Path, name: str, *, body: str = "# Demo\n", generated: bool = False
) -> Path:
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
    if generated:
        (skill_dir / ".skill-bridge.json").write_text(
            '{"generated-by": "skill-bridge"}\n', encoding="utf-8"
        )
    return skill_dir


def _set_trashed_at(entry, when: datetime) -> None:
    meta = entry.entry_dir / META_FILENAME
    data = json.loads(meta.read_text(encoding="utf-8"))
    data["trashed-at"] = when.astimezone(timezone.utc).isoformat(timespec="seconds")
    meta.write_text(json.dumps(data), encoding="utf-8")


def write_profiles_config(
    tmp_path: Path, profiles: dict, *, default: str = "test"
) -> Path:
    config = {"default_profile": default, "profiles": profiles}
    path = tmp_path / "skill-bridge.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path


def write_config(tmp_path: Path, source: Path, target: Path) -> Path:
    return write_profiles_config(
        tmp_path,
        {
            "test": {
                "source": {"format": "generic", "path": str(source)},
                "targets": [{"format": "hermes", "path": str(target)}],
                "watch": True,
                "validate": True,
            }
        },
    )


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


def test_uninstall_stale_only_records_profile_lock_without_config_flag(
    tmp_path, monkeypatch
):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)
    shutil.rmtree(source / "demo")
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(
        main,
        [
            "uninstall",
            "--harness",
            "hermes",
            "--to-path",
            str(target),
            "--stale-only",
        ],
    )

    assert result.exit_code == 0, result.output
    entries = list_trash()
    assert len(entries) == 1
    assert entries[0].action == "uninstall"
    assert lock_path(config) in entries[0].lock_paths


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
    entries = [entry for entry in list_trash() if entry.action == "conflict"]
    assert len(entries) == 2
    assert {entry.action for entry in entries} == {"conflict"}
    assert all("kept claude-code" in entry.reason for entry in entries)
    claude_entry = next(
        entry for entry in entries if entry.original_path == (claude / "demo").resolve()
    )

    with pytest.raises(TrashError, match="already exists"):
        restore_entry(claude_entry)
    assert "<<<<<<<" not in (claude / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert len([entry for entry in list_trash() if entry.action == "conflict"]) == 2

    restore_entry(claude_entry, force=True)

    assert "<<<<<<<" in (claude / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert "<<<<<<<" not in (hermes / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert len([entry for entry in list_trash() if entry.action == "conflict"]) == 1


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
    replaced = list_trash()
    assert len(replaced) == 1
    assert replaced[0].action == "restore"
    assert replaced[0].original_path == source.resolve()
    assert "# New" in (replaced[0].copy_dir / "SKILL.md").read_text(encoding="utf-8")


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
    replaced = list_trash()
    assert len(replaced) == 1
    assert replaced[0].kind == "file"
    assert replaced[0].action == "restore"
    assert replaced[0].original_path == source.resolve()
    assert replaced[0].copy_dir.read_text(encoding="utf-8") == "not a directory\n"

    restore_entry(replaced[0], force=True)

    assert source.is_file()
    assert source.read_text(encoding="utf-8") == "not a directory\n"


def test_restore_force_saves_the_replaced_copy_and_undo_brings_it_back(tmp_path):
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    write_skill(source.parent, "demo", body="# New\n")

    restore_entries([entry], force=True)

    assert "# Old" in (source / "SKILL.md").read_text(encoding="utf-8")
    replaced = list_trash()
    assert len(replaced) == 1
    assert replaced[0].action == "restore"
    assert replaced[0].original_path == source.resolve()
    assert replaced[0].batch_id
    assert "# New" in (replaced[0].copy_dir / "SKILL.md").read_text(encoding="utf-8")
    assert list(tmp_path.glob(".skill-bridge-tmp-*")) == []

    undo_last(force=True)

    assert "# New" in (source / "SKILL.md").read_text(encoding="utf-8")
    after_undo = list_trash()
    assert [item.action for item in after_undo] == ["restore"]
    assert "# Old" in (after_undo[0].copy_dir / "SKILL.md").read_text(encoding="utf-8")


def test_forced_restore_keeps_replaced_hand_written_skill_safe_from_automatic_pruning(
    tmp_path, monkeypatch
):
    source = write_skill(tmp_path / "src", "demo", body="# Old\n", generated=True)
    entry = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    shutil.rmtree(source)
    write_skill(source.parent, "demo", body="# Hand-written\n")
    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "0")
    monkeypatch.setenv(TRASH_MAX_BYTES_ENV, "0B")

    restore_entries([entry], force=True)

    assert "# Old" in (source / "SKILL.md").read_text(encoding="utf-8")
    restored = list_trash()
    assert len(restored) == 1
    replaced = restored[0]
    assert replaced.action == "restore"
    assert not (replaced.copy_dir / ".skill-bridge.json").exists()
    assert "# Hand-written" in (replaced.copy_dir / "SKILL.md").read_text(
        encoding="utf-8"
    )

    ordinary = write_skill(tmp_path / "other", "ordinary", generated=True)
    ordinary_entry = trash_copy(
        ordinary,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )

    remaining = {item.id for item in list_trash()}
    assert remaining == {replaced.id, ordinary_entry.id}
    assert "# Hand-written" in (replaced.copy_dir / "SKILL.md").read_text(
        encoding="utf-8"
    )


def test_forced_restore_keeps_the_config_it_replaces_with_the_old_copy(tmp_path):
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("old-config\n", encoding="utf-8")
    entry = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="uninstall",
        action="uninstall",
        config_snapshots=[(config, "snapshot-config\n")],
    )
    write_skill(source.parent, "demo", body="# New\n")
    config.write_text("new-config\n", encoding="utf-8")

    restore_entry(entry, force=True)

    assert "# Old" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert config.read_text(encoding="utf-8") == "snapshot-config\n"
    replaced = list_trash()
    assert len(replaced) == 1
    assert replaced[0].config_snapshots == ((config, "new-config\n"),)

    restore_entry(replaced[0], force=True)

    assert "# New" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert config.read_text(encoding="utf-8") == "new-config\n"


def test_forced_restore_rolls_back_when_a_config_cannot_be_written(
    tmp_path, monkeypatch
):
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("current-config\n", encoding="utf-8")
    entry = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="uninstall",
        action="uninstall",
        config_snapshots=[(config, "snapshot-config\n")],
    )
    write_skill(source.parent, "demo", body="# New\n")
    original = trash.atomic_write_text

    def broken(path, text):
        if Path(path) == config:
            raise OSError("disk full")
        original(path, text)

    monkeypatch.setattr(trash, "atomic_write_text", broken)
    with pytest.raises(TrashError, match="could not restore"):
        restore_entry(entry, force=True)

    assert "# New" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert config.read_text(encoding="utf-8") == "current-config\n"
    assert [item.id for item in list_trash()] == [entry.id]
    assert list(tmp_path.glob(".skill-bridge-tmp-*")) == []


def test_forced_restore_removes_its_trash_copy_when_staging_fails(
    tmp_path, monkeypatch
):
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    write_skill(source.parent, "demo", body="# New\n")

    def broken(destination):
        raise OSError("no space")

    monkeypatch.setattr(trash, "_create_restore_staging", broken)
    with pytest.raises(TrashError, match="could not restore"):
        restore_entry(entry, force=True)

    assert "# New" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert [item.id for item in list_trash()] == [entry.id]


def test_restore_force_replaces_a_symlink_without_changing_its_target(tmp_path):
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    target = write_skill(tmp_path / "elsewhere", "real", body="# Real\n")
    try:
        source.symlink_to(target, target_is_directory=True)
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")
    mode = target.stat().st_mode & 0o777

    restore_entry(entry, force=True)

    assert source.is_dir() and not source.is_symlink()
    assert "# Old" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert "# Real" in (target / "SKILL.md").read_text(encoding="utf-8")
    assert target.stat().st_mode & 0o777 == mode
    replaced = list_trash()
    assert len(replaced) == 1
    assert replaced[0].kind == "file"
    assert replaced[0].copy_dir.is_symlink()
    assert replaced[0].original_path == source.parent.resolve() / source.name
    # Windows returns the NT substitute path (\\?\C:\... or \\?\UNC\...).
    link_target = os.readlink(replaced[0].copy_dir)
    if link_target.startswith("\\\\?\\"):
        link_target = link_target[4:]
        if link_target.startswith("UNC\\"):
            link_target = "\\\\" + link_target[4:]
    assert os.path.realpath(link_target) == os.path.realpath(target)


def test_forced_restore_saves_a_config_it_replaces_without_a_copy(tmp_path):
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("current-config\n", encoding="utf-8")
    entry = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="uninstall",
        action="uninstall",
        config_snapshots=[(config, "snapshot-config\n")],
    )
    shutil.rmtree(source)
    config.write_text("new-config\n", encoding="utf-8")

    restore_entry(entry, force=True)

    assert "# Old" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert config.read_text(encoding="utf-8") == "snapshot-config\n"
    saved = list_trash()
    assert len(saved) == 1
    assert saved[0].kind == "file"
    assert saved[0].target_format == "config"
    assert saved[0].copy_dir.read_text(encoding="utf-8") == "new-config\n"

    undo_last(force=True)

    assert config.read_text(encoding="utf-8") == "new-config\n"


def test_trash_pin_protects_an_entry_from_pruning(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    monkeypatch.setenv(TRASH_MAX_AGE_ENV, "3650d")
    keep_entry = trash_copy(
        write_skill(tmp_path / "keep", "keep", generated=True),
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    drop_entry = trash_copy(
        write_skill(tmp_path / "drop", "drop", generated=True),
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    fresh_entry = trash_copy(
        write_skill(tmp_path / "fresh", "fresh", generated=True),
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    _set_trashed_at(keep_entry, datetime.now(timezone.utc) - timedelta(days=40))
    _set_trashed_at(drop_entry, datetime.now(timezone.utc) - timedelta(days=35))
    runner = CliRunner()

    pinned = runner.invoke(main, ["trash", "pin", keep_entry.id])
    assert pinned.exit_code == 0, pinned.output
    assert "pinned" in pinned.output

    listed = runner.invoke(main, ["trash", "list"])
    assert listed.exit_code == 0, listed.output
    lines = listed.output.splitlines()
    assert any("keep (hermes)" in line and "pinned" in line for line in lines)
    assert not any("drop (hermes)" in line and "pinned" in line for line in lines)
    listed_json = runner.invoke(main, ["trash", "list", "--json"])
    rows = {row["skill"]: row for row in json.loads(listed_json.output)["entries"]}
    assert rows["keep"]["pinned"] is True
    assert rows["keep"]["protected"] is True
    assert "pinned" not in rows["drop"]

    # Automatic pruning keeps the pinned entry even though it is older than
    # the limit and is not the newest entry.
    pruned = prune_trash(older_than=timedelta(days=30), keep_newest=True)
    assert [entry.id for entry in pruned] == [drop_entry.id]
    assert {entry.id for entry in list_trash()} == {keep_entry.id, fresh_entry.id}

    refused = runner.invoke(main, ["trash", "prune", "--older-than", "30d"])
    assert refused.exit_code == 1
    assert "protected" in refused.output
    assert {entry.id for entry in list_trash()} == {keep_entry.id, fresh_entry.id}

    unpinned = runner.invoke(main, ["trash", "unpin", keep_entry.id])
    assert unpinned.exit_code == 0, unpinned.output
    assert "unpinned" in unpinned.output

    removed = runner.invoke(main, ["trash", "prune", "--older-than", "30d"])
    assert removed.exit_code == 0, removed.output
    assert [entry.id for entry in list_trash()] == [fresh_entry.id]

    missing = runner.invoke(main, ["trash", "pin", "no-such-entry"])
    assert missing.exit_code == 1


def test_restore_force_dry_run_previews_replaced_copy_and_config(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("current-config\n", encoding="utf-8")
    entry = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="uninstall",
        action="uninstall",
        config_snapshots=[(config, "snapshot-config\n")],
    )
    shutil.rmtree(source)
    write_skill(source.parent, "demo", body="# Hand-written\n")
    config.write_text("new-config\n", encoding="utf-8")
    runner = CliRunner()

    preview = runner.invoke(main, ["restore", entry.id, "--force", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "would restore demo (hermes)" in preview.output
    assert f"would replace {entry.original_path}" in preview.output
    assert f"would write config {config}" in preview.output
    assert "saved in the trash first" in preview.output
    assert "# Hand-written" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert config.read_text(encoding="utf-8") == "new-config\n"
    assert [item.id for item in list_trash()] == [entry.id]

    preview_json = runner.invoke(
        main, ["restore", entry.id, "--force", "--dry-run", "--json"]
    )
    assert preview_json.exit_code == 0, preview_json.output
    row = json.loads(preview_json.output)["entries"][0]
    assert row["would-replace"] is True
    assert row["would-write-configs"] == [str(config)]
    assert row["would-save-to-trash"] == [str(entry.original_path), str(config)]

    undo_preview = runner.invoke(main, ["undo", "--force", "--dry-run"])
    assert undo_preview.exit_code == 0, undo_preview.output
    assert f"would replace {entry.original_path}" in undo_preview.output

    refused = runner.invoke(main, ["restore", entry.id, "--dry-run"])
    assert refused.exit_code == 1
    assert "already exists" in refused.output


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
    replaced = list_trash()
    assert entry.id not in [item.id for item in replaced]
    assert len(replaced) == 1
    assert replaced[0].action == "restore"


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


def test_a_copy_moved_before_metadata_is_written_is_still_listed(tmp_path, monkeypatch):
    source = write_skill(tmp_path / "src", "demo", body="# Crash\n")

    def interrupted(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("skill_bridge.trash._write_meta", interrupted)

    with pytest.raises(OSError, match="disk full"):
        trash_copy(
            source,
            target_format=AgentFormat.HERMES,
            reason="created by skill-bridge",
            action="uninstall",
        )

    assert not source.exists()
    entries = list_trash()
    assert len(entries) == 1
    entry = entries[0]
    assert entry.skill_name == "demo"
    assert entry.original_path == source.resolve()
    assert entry.action == "uninstall"
    assert (entry.copy_dir / "SKILL.md").is_file()
    assert not (entry.entry_dir / META_FILENAME).exists()
    assert (entry.entry_dir / INTENT_FILENAME).is_file()

    restore_entry(entry)

    assert "# Crash" in (source / "SKILL.md").read_text(encoding="utf-8")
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
    assert [entry for entry in list_trash() if entry.action == "conflict"] == []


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


def test_parse_size_accepts_units_and_rejects_bad_values():
    assert parse_size("0") == 0
    assert parse_size("1024") == 1024
    assert parse_size("1KB") == 1024
    assert parse_size("1.5 MiB") == int(1.5 * 1024**2)
    assert parse_size("2GB") == 2 * 1024**3
    with pytest.raises(ValueError, match="invalid size"):
        parse_size("10XB")
    with pytest.raises(ValueError, match="invalid size"):
        parse_size("10i")


def test_trash_max_bytes_falls_back_when_env_is_invalid(monkeypatch):
    monkeypatch.setenv(TRASH_MAX_BYTES_ENV, "not-a-size")
    assert trash_max_bytes() == MAX_BYTES
    monkeypatch.setenv(TRASH_MAX_BYTES_ENV, "2KB")
    assert trash_max_bytes() == 2048


def test_restore_empty_removes_all_entries_and_supports_dry_run(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    for name in ("one", "two"):
        source = write_skill(tmp_path / name, name)
        trash_copy(
            source,
            target_format=AgentFormat.HERMES,
            reason="created by skill-bridge",
            action="uninstall",
        )
    assert trash_size() > 0

    preview = CliRunner().invoke(main, ["restore", "--empty", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "Would empty 2 copy(ies)" in preview.output
    assert "freeing" in preview.output
    assert len(list_trash()) == 2

    result = CliRunner().invoke(main, ["restore", "--empty"])
    assert result.exit_code == 0, result.output
    assert "Emptied 2 copy(ies)" in result.output
    assert list_trash() == []

    again = CliRunner().invoke(main, ["restore", "--empty"])
    assert again.exit_code == 0, again.output
    assert "Trash is empty." in again.output


def test_restore_max_size_removes_oldest_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    for name in ("old", "new"):
        source = write_skill(tmp_path / name, name, body="x" * 2000, generated=True)
        trash_copy(
            source,
            target_format=AgentFormat.HERMES,
            reason="created by skill-bridge",
            action="uninstall",
        )
    entries = list_trash()
    newest = entries[0]
    limit = trash_entry_size(newest)

    preview = CliRunner().invoke(
        main, ["restore", "--max-size", f"{limit}B", "--dry-run"]
    )
    assert preview.exit_code == 0, preview.output
    assert "Would remove 1 copy(ies)" in preview.output
    assert len(list_trash()) == 2

    result = CliRunner().invoke(main, ["restore", "--max-size", f"{limit}B"])
    assert result.exit_code == 0, result.output
    assert "Removed 1 copy(ies)" in result.output
    assert [entry.id for entry in list_trash()] == [newest.id]

    again = CliRunner().invoke(main, ["restore", "--max-size", f"{limit}B"])
    assert again.exit_code == 0, again.output
    assert "Nothing to prune." in again.output


def test_automatic_trash_cap_removes_oldest_entry(tmp_path, monkeypatch):
    first = write_skill(tmp_path / "one", "old", body="x" * 2000, generated=True)
    first_entry = trash_copy(
        first,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    limit = trash_entry_size(first_entry)
    monkeypatch.setenv(TRASH_MAX_BYTES_ENV, f"{limit}B")

    second = write_skill(tmp_path / "two", "new", body="y" * 2000, generated=True)
    second_entry = trash_copy(
        second,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    assert [entry.id for entry in list_trash()] == [second_entry.id]
    assert not first_entry.entry_dir.exists()

    monkeypatch.setenv(TRASH_MAX_BYTES_ENV, "0B")
    third = write_skill(tmp_path / "three", "newest", body="z" * 2000, generated=True)
    third_entry = trash_copy(
        third,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    assert [entry.id for entry in list_trash()] == [third_entry.id]


def test_automatic_prune_keeps_hand_written_skill_and_config_snapshot(
    tmp_path, monkeypatch
):
    source = tmp_path / "src"
    hand = write_skill(source, "hand")
    hand_entry = trash_copy(
        hand,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    generated = write_skill(source, "generated", generated=True)
    config = tmp_path / "skill-bridge.yaml"
    config_entry = snapshot_copy(
        generated,
        target_format=AgentFormat.HERMES,
        reason="uninstall",
        action="uninstall",
        config_snapshots=[(config, "profiles: {}\n")],
    )
    config_file = tmp_path / "other.yaml"
    config_file.write_text("old-config\n", encoding="utf-8")
    config_file_entry = snapshot_file(
        config_file,
        target_format="config",
        reason="config replaced by restoring old",
        action="restore",
    )
    ordinary = write_skill(source, "ordinary", generated=True)
    ordinary_entry = trash_copy(
        ordinary,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    old = datetime.now(timezone.utc) - timedelta(days=40)
    for entry in (hand_entry, config_entry, config_file_entry, ordinary_entry):
        _set_trashed_at(entry, old)
    monkeypatch.setenv(TRASH_MAX_AGE_ENV, "30d")
    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "1")
    monkeypatch.setenv(TRASH_MAX_BYTES_ENV, "0B")

    newest = write_skill(source, "newest", generated=True)
    newest_entry = trash_copy(
        newest,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )

    remaining = {entry.id for entry in list_trash()}
    assert remaining == {
        hand_entry.id,
        config_entry.id,
        config_file_entry.id,
        newest_entry.id,
    }
    assert not ordinary_entry.entry_dir.exists()

    assert {entry.id for entry in prune_trash(max_entries=0)} == remaining
    assert list_trash() == []


def test_trash_group_lists_and_empties(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = write_skill(tmp_path / "src", "demo")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )

    listed = CliRunner().invoke(main, ["trash", "list"])
    assert listed.exit_code == 0, listed.output
    assert entry.id in listed.output
    assert "demo (hermes)" in listed.output

    emptied = CliRunner().invoke(main, ["trash", "empty"])
    assert emptied.exit_code == 0, emptied.output
    assert "Emptied 1 copy(ies)" in emptied.output
    assert list_trash() == []


def test_trash_group_prune_removes_oldest(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    for name in ("old", "new"):
        source = write_skill(tmp_path / name, name, body="x" * 2000, generated=True)
        trash_copy(
            source,
            target_format=AgentFormat.HERMES,
            reason="created by skill-bridge",
            action="uninstall",
        )
    newest = list_trash()[0]
    limit = trash_entry_size(newest)

    preview = CliRunner().invoke(
        main, ["trash", "prune", "--max-size", f"{limit}B", "--dry-run"]
    )
    assert preview.exit_code == 0, preview.output
    assert "Would remove 1 copy(ies)" in preview.output
    assert len(list_trash()) == 2

    result = CliRunner().invoke(main, ["trash", "prune", "--max-size", f"{limit}B"])
    assert result.exit_code == 0, result.output
    assert "Removed 1 copy(ies)" in result.output
    assert [entry.id for entry in list_trash()] == [newest.id]


def test_explicit_prune_requires_force_for_protected_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = write_skill(tmp_path / "src", "hand")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    _set_trashed_at(entry, datetime.now(timezone.utc) - timedelta(days=40))
    runner = CliRunner()

    preview = runner.invoke(
        main, ["trash", "prune", "--older-than", "30d", "--dry-run"]
    )
    assert preview.exit_code == 0, preview.output
    assert "protected" in preview.output.lower()
    assert "--force" in preview.output
    assert [item.id for item in list_trash()] == [entry.id]

    refused = runner.invoke(main, ["trash", "prune", "--older-than", "30d"])
    assert refused.exit_code == 1
    assert "Refusing to remove protected trash entries" in refused.output
    assert "--force" in refused.output
    assert [item.id for item in list_trash()] == [entry.id]

    restore_refused = runner.invoke(main, ["restore", "--older-than", "30d"])
    assert restore_refused.exit_code == 1
    assert "Refusing to remove protected trash entries" in restore_refused.output
    assert [item.id for item in list_trash()] == [entry.id]

    forced = runner.invoke(main, ["trash", "prune", "--older-than", "30d", "--force"])
    assert forced.exit_code == 0, forced.output
    assert list_trash() == []


def test_trash_list_marks_protected_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    hand = write_skill(tmp_path / "hand", "hand")
    trash_copy(
        hand,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    made = write_skill(tmp_path / "made", "made", generated=True)
    trash_copy(
        made,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    runner = CliRunner()

    listed = runner.invoke(main, ["trash", "list"])
    assert listed.exit_code == 0, listed.output
    lines = listed.output.splitlines()
    assert any("hand (hermes)" in line and "protected" in line for line in lines)
    assert not any("made (hermes)" in line and "protected" in line for line in lines)

    listed_json = runner.invoke(main, ["trash", "list", "--json"])
    assert listed_json.exit_code == 0, listed_json.output
    rows = {row["skill"]: row for row in json.loads(listed_json.output)["entries"]}
    assert rows["hand"]["protected"] is True
    assert "protected" not in rows["made"]


def test_trash_prune_dry_run_marks_protected_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    old = datetime.now(timezone.utc) - timedelta(days=40)
    hand = write_skill(tmp_path / "hand", "hand")
    hand_entry = trash_copy(
        hand,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    _set_trashed_at(hand_entry, old)
    made = write_skill(tmp_path / "made", "made", generated=True)
    made_entry = trash_copy(
        made,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    _set_trashed_at(made_entry, old)
    runner = CliRunner()

    preview = runner.invoke(
        main, ["trash", "prune", "--older-than", "30d", "--dry-run"]
    )
    assert preview.exit_code == 0, preview.output
    lines = preview.output.splitlines()
    assert any("hand (hermes)" in line and "protected" in line for line in lines)
    assert not any("made (hermes)" in line and "protected" in line for line in lines)

    preview_json = runner.invoke(
        main, ["trash", "prune", "--older-than", "30d", "--dry-run", "--json"]
    )
    assert preview_json.exit_code == 0, preview_json.output
    rows = {row["skill"]: row for row in json.loads(preview_json.output)["entries"]}
    assert rows["hand"]["protected"] is True
    assert "protected" not in rows["made"]


def test_empty_trash_removes_incomplete_entries(tmp_path):
    source = write_skill(tmp_path / "src", "demo")
    trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    incomplete = trash_root() / "incomplete"
    (incomplete / COPY_DIRNAME).mkdir(parents=True)
    (incomplete / COPY_DIRNAME / "file.txt").write_text("x", encoding="utf-8")

    removed = empty_trash()

    assert len(removed) == 1
    assert list(trash_root().iterdir()) == []


def test_prune_trash_keeps_newest_when_it_alone_exceeds_limit(tmp_path):
    source = write_skill(tmp_path / "src", "demo", generated=True)
    trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )

    assert prune_trash(max_bytes=0, keep_newest=True) == []
    assert len(list_trash()) == 1

    removed = prune_trash(max_bytes=0)
    assert len(removed) == 1
    assert list_trash() == []
    with pytest.raises(ValueError, match="negative"):
        prune_trash(max_bytes=-1)


def test_restore_cleanup_options_conflict(tmp_path):
    source = write_skill(tmp_path / "src", "demo")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )

    both = CliRunner().invoke(main, ["restore", "--all", "--empty"])
    assert both.exit_code == 2
    assert "Use one of --all, --empty or --max-size" in both.output

    with_entry = CliRunner().invoke(main, ["restore", "--empty", entry.id])
    assert with_entry.exit_code == 2
    assert "Use --empty or entry ids, not both" in with_entry.output

    max_entry = CliRunner().invoke(main, ["restore", "--max-size", "1MB", entry.id])
    assert max_entry.exit_code == 2
    assert "Use --max-size or entry ids, not both" in max_entry.output

    empty_max = CliRunner().invoke(main, ["restore", "--empty", "--max-size", "1MB"])
    assert empty_max.exit_code == 2
    assert "Use one of --all, --empty or --max-size" in empty_max.output

    bad = CliRunner().invoke(main, ["restore", "--max-size", "nope"])
    assert bad.exit_code == 2
    assert "invalid size" in bad.output

    negative = CliRunner().invoke(main, ["restore", "--max-entries=-1"])
    assert negative.exit_code == 2
    assert "must be zero or more" in negative.output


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
    entries = [entry for entry in list_trash() if entry.action == "conflict"]
    assert len(entries) == 2
    assert all(entry.action == "conflict" for entry in entries)


def test_sync_refresh_saves_replaced_copy_to_trash(tmp_path):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo", body="# First\n")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)

    write_skill(source, "demo", body="# Second\n")
    run_sync(config_path=config)

    entries = [entry for entry in list_trash() if entry.action == "sync"]
    assert len(entries) == 1
    assert entries[0].original_path == (target / "demo").resolve()
    assert entries[0].batch_id
    assert "# Second" in (target / "demo" / "SKILL.md").read_text(encoding="utf-8")

    restore_entry(entries[0], force=True)
    assert "# First" in (target / "demo" / "SKILL.md").read_text(encoding="utf-8")


def test_convert_force_saves_replaced_copy_to_trash(tmp_path):
    source = write_skill(tmp_path / "src", "demo", body="# First\n")
    out = tmp_path / "out"
    runner = CliRunner()

    first = runner.invoke(
        main, ["convert", str(source), "--to", "hermes", "-o", str(out), "--force"]
    )
    assert first.exit_code == 0, first.output

    write_skill(source.parent, "demo", body="# Second\n")
    second = runner.invoke(
        main, ["convert", str(source), "--to", "hermes", "-o", str(out), "--force"]
    )
    assert second.exit_code == 0, second.output

    entries = [entry for entry in list_trash() if entry.action == "convert"]
    assert len(entries) == 1
    assert "# First" in (entries[0].copy_dir / "SKILL.md").read_text(encoding="utf-8")


def test_restore_puts_back_profile_config_after_uninstall(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)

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
    assert not config.exists()
    entry = next(entry for entry in list_trash() if entry.action == "uninstall")
    assert entry.config_snapshots
    assert entry.id in result.output

    restore_entry(entry)
    assert config.exists()
    assert "test" in load_config(config).profiles


def test_remove_profile_can_trash_copies_and_dry_run(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)
    runner = CliRunner()

    preview = runner.invoke(
        main,
        [
            "remove",
            "test",
            "--config",
            str(config),
            "--trash-copies",
            "--dry-run",
        ],
    )
    assert preview.exit_code == 0, preview.output
    assert "Would remove profile 'test'" in preview.output
    assert config.exists()
    assert (target / "demo").is_dir()

    result = runner.invoke(
        main,
        ["remove", "test", "--config", str(config), "--trash-copies"],
    )
    assert result.exit_code == 0, result.output
    assert not config.exists()
    assert not (target / "demo").exists()
    entry = next(entry for entry in list_trash() if entry.action == "remove")
    restore_entry(entry)
    assert (target / "demo").is_dir()


def test_undo_restores_newest_batch_of_sync_entries(tmp_path):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "one", body="# First one\n")
    write_skill(source, "two", body="# First two\n")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)

    write_skill(source, "one", body="# Second one\n")
    write_skill(source, "two", body="# Second two\n")
    run_sync(config_path=config)

    entries = [entry for entry in list_trash() if entry.action == "sync"]
    assert len(entries) == 2
    assert len({entry.batch_id for entry in entries}) == 1

    restored = undo_last(force=True)

    assert len(restored) == 2
    assert [entry for entry in list_trash() if entry.action == "sync"] == []
    assert "# First one" in (target / "one" / "SKILL.md").read_text(encoding="utf-8")
    assert "# First two" in (target / "two" / "SKILL.md").read_text(encoding="utf-8")


def test_parse_age_and_trash_limits(monkeypatch):
    assert parse_age("30d") == timedelta(days=30)
    assert parse_age("12h") == timedelta(hours=12)
    with pytest.raises(ValueError, match="invalid age"):
        parse_age("30x")

    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "5")
    assert trash_max_entries() == 5
    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "nope")
    assert trash_max_entries() == 200
    monkeypatch.setenv(TRASH_MAX_AGE_ENV, "7d")
    assert trash_max_age() == timedelta(days=7)
    monkeypatch.setenv(TRASH_MAX_AGE_ENV, "nope")
    assert trash_max_age() == timedelta(days=30)


def test_prune_by_age_and_count_and_automatic_limits(tmp_path, monkeypatch):
    source = tmp_path / "src"
    entries = []
    for name in ("old", "mid", "new"):
        skill = write_skill(source, name, generated=True)
        entries.append(
            trash_copy(
                skill,
                target_format=AgentFormat.HERMES,
                reason="test",
                action="test",
            )
        )
    now = datetime.now(timezone.utc)
    by_name = {entry.skill_name: entry for entry in entries}
    _set_trashed_at(by_name["old"], now - timedelta(days=40))
    _set_trashed_at(by_name["mid"], now - timedelta(days=10))
    _set_trashed_at(by_name["new"], now)

    removed = prune_trash(max_bytes=2**63, older_than=timedelta(days=30))
    assert [entry.skill_name for entry in removed] == ["old"]

    removed = prune_trash(max_bytes=2**63, max_entries=1)
    assert [entry.skill_name for entry in removed] == ["mid"]
    assert [entry.skill_name for entry in list_trash()] == ["new"]

    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "1")
    extra = write_skill(source, "extra", generated=True)
    trash_copy(
        extra,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    assert [entry.skill_name for entry in list_trash()] == ["extra"]


def test_restore_all_does_not_prune_entries_that_are_still_waiting(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "2")
    source = tmp_path / "src"
    for name in ("one", "two"):
        skill = write_skill(source, name, body=f"# Old {name}\n", generated=True)
        trash_copy(
            skill,
            target_format=AgentFormat.HERMES,
            reason="test",
            action="test",
        )
        write_skill(source, name, body=f"# New {name}\n", generated=True)
    waiting = list_trash()
    assert len(waiting) == 2

    restore_entries(waiting, force=True)

    assert sorted(entry.action for entry in list_trash()) == ["restore", "restore"]
    for name in ("one", "two"):
        assert f"# Old {name}" in (source / name / "SKILL.md").read_text(
            encoding="utf-8"
        )


def test_restore_prunes_old_entries_after_a_replacement(tmp_path, monkeypatch):
    source = tmp_path / "src"
    older = write_skill(source, "older", body="# Older\n", generated=True)
    snapshot_copy(
        older,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    newer = write_skill(source, "newer", body="# Newer\n", generated=True)
    new_entry = snapshot_copy(
        newer,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    assert len(list_trash()) == 2
    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "1")

    restore_entry(new_entry, force=True)

    remaining = list_trash()
    assert [entry.action for entry in remaining] == ["restore"]
    assert remaining[0].skill_name == "newer"
    assert older.is_dir()


def test_trash_prune_cli_older_than_and_max_entries_json(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = tmp_path / "src"
    entries = []
    for name in ("old", "mid", "new"):
        skill = write_skill(source, name, generated=True)
        entries.append(
            trash_copy(
                skill,
                target_format=AgentFormat.HERMES,
                reason="test",
                action="test",
            )
        )
    now = datetime.now(timezone.utc)
    by_name = {entry.skill_name: entry for entry in entries}
    _set_trashed_at(by_name["old"], now - timedelta(days=40))
    _set_trashed_at(by_name["mid"], now - timedelta(days=10))
    _set_trashed_at(by_name["new"], now)
    runner = CliRunner()

    aged = runner.invoke(main, ["trash", "prune", "--older-than", "30d", "--json"])
    assert aged.exit_code == 0, aged.output
    doc = json.loads(aged.output)
    assert [row["skill"] for row in doc["entries"]] == ["old"]

    counted = runner.invoke(main, ["trash", "prune", "--max-entries", "1", "--json"])
    assert counted.exit_code == 0, counted.output
    doc = json.loads(counted.output)
    assert [row["skill"] for row in doc["entries"]] == ["mid"]


def test_trash_removal_clears_read_only_files(tmp_path):
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    (entry.copy_dir / "SKILL.md").chmod(0o400)
    removed = empty_trash()
    assert len(removed) == 1
    assert list(trash_root().iterdir()) == []

    old = write_skill(tmp_path / "src", "demo", body="# Old\n")
    entry = trash_copy(
        old,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    write_skill(tmp_path / "src", "demo", body="# New\n")
    (tmp_path / "src" / "demo" / "SKILL.md").chmod(0o400)
    restore_entry(entry, force=True)
    assert "# Old" in (tmp_path / "src" / "demo" / "SKILL.md").read_text(
        encoding="utf-8"
    )


def test_trash_lock_path_is_outside_trash_root(tmp_path):
    source = write_skill(tmp_path / "src", "demo")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    assert entry.entry_dir.exists()
    assert trash_lock_path().exists()
    assert trash_lock_path().parent == trash_root().parent


def test_restore_and_sync_json_include_trash_ids(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo", body="# First\n")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)
    write_skill(source, "demo", body="# Second\n")
    runner = CliRunner()

    synced = runner.invoke(main, ["sync", "--config", str(config), "--json"])
    assert synced.exit_code == 0, synced.output
    document = json.loads(synced.output)
    trash_id = document["conversions"][0]["trash"]
    assert trash_id is not None
    assert find_entry(trash_id).id == trash_id

    listed = runner.invoke(main, ["trash", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    assert json.loads(listed.output)["entries"][0]["id"] == trash_id

    restored = runner.invoke(main, ["restore", trash_id, "--force", "--json"])
    assert restored.exit_code == 0, restored.output
    document = json.loads(restored.output)
    assert document["entries"][0]["id"] == trash_id
    assert document["entries"][0]["restored-path"] == str(target / "demo")
    assert len(document["entries"][0]["replaced"]) == 1
    saved_id = document["entries"][0]["replaced"][0]
    assert find_entry(saved_id).action == "restore"


def test_restore_and_undo_report_the_entries_that_save_what_they_replace(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(cli.console, "width", 400)
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo", body="# First\n")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)
    write_skill(source, "demo", body="# Second\n")
    runner = CliRunner()
    synced = runner.invoke(main, ["sync", "--config", str(config), "--json"])
    assert synced.exit_code == 0, synced.output
    first_id = json.loads(synced.output)["conversions"][0]["trash"]
    assert first_id
    assert "# Second" in (target / "demo" / "SKILL.md").read_text(encoding="utf-8")

    restored = runner.invoke(main, ["restore", first_id, "--force"])
    assert restored.exit_code == 0, restored.output
    assert "saved what it replaced in the trash:" in restored.output
    saved = [entry for entry in list_trash() if entry.action == "restore"]
    assert len(saved) == 1
    assert saved[0].id in restored.output
    assert "# First" in (target / "demo" / "SKILL.md").read_text(encoding="utf-8")

    undone = runner.invoke(main, ["undo", "--force", "--json"])
    assert undone.exit_code == 0, undone.output
    document = json.loads(undone.output)
    replaced_ids = document["entries"][0]["replaced"]
    assert len(replaced_ids) == 1
    assert find_entry(replaced_ids[0]).id == replaced_ids[0]
    assert "# Second" in (target / "demo" / "SKILL.md").read_text(encoding="utf-8")

    restored_json = runner.invoke(
        main, ["restore", replaced_ids[0], "--force", "--json"]
    )
    assert restored_json.exit_code == 0, restored_json.output
    document = json.loads(restored_json.output)
    assert len(document["entries"][0]["replaced"]) == 1
    assert "# First" in (target / "demo" / "SKILL.md").read_text(encoding="utf-8")


def test_restore_adds_a_removed_profile_back_to_an_existing_config(tmp_path):
    source, target = tmp_path / "src", tmp_path / "tgt"
    other_source, other_target = tmp_path / "other-src", tmp_path / "other-tgt"
    write_skill(source, "demo")
    config = write_profiles_config(
        tmp_path,
        {
            "test": {
                "source": {"format": "generic", "path": str(source)},
                "targets": [{"format": "hermes", "path": str(target)}],
                "watch": True,
                "validate": True,
            },
            "other": {
                "source": {"format": "generic", "path": str(other_source)},
                "targets": [{"format": "cursor", "path": str(other_target)}],
                "watch": True,
                "validate": True,
            },
        },
    )
    run_sync(profile_name="test", config_path=config)

    removed = CliRunner().invoke(
        main, ["remove", "test", "--config", str(config), "--trash-copies"]
    )
    assert removed.exit_code == 0, removed.output
    after_remove = load_config(config)
    assert "test" not in after_remove.profiles
    assert after_remove.default_profile == "other"
    entry = next(item for item in list_trash() if item.action == "remove")

    restore_entry(entry)

    merged = load_config(config)
    assert set(merged.profiles) == {"test", "other"}
    assert merged.default_profile == "test"
    assert os.path.realpath(
        merged.profiles["test"].targets[0].path
    ) == os.path.realpath(target)
    assert (target / "demo" / "SKILL.md").is_file()


def test_restore_adds_a_dropped_target_back_to_its_profile(tmp_path):
    source = tmp_path / "src"
    hermes, cursor = tmp_path / "hermes", tmp_path / "cursor"
    write_skill(source, "demo")
    config = write_profiles_config(
        tmp_path,
        {
            "test": {
                "source": {"format": "generic", "path": str(source)},
                "targets": [
                    {"format": "hermes", "path": str(hermes)},
                    {"format": "cursor", "path": str(cursor)},
                ],
                "watch": True,
                "validate": True,
            }
        },
    )
    run_sync(config_path=config)
    assert (hermes / "demo").is_dir() and (cursor / "demo").is_dir()

    result = CliRunner().invoke(
        main,
        [
            "uninstall",
            "--harness",
            "hermes",
            "--to-path",
            str(hermes),
            "--config",
            str(config),
        ],
    )
    assert result.exit_code == 0, result.output
    after_uninstall = load_config(config)
    assert [
        target.format.value for target in after_uninstall.profiles["test"].targets
    ] == ["cursor"]
    entry = next(item for item in list_trash() if item.action == "uninstall")

    restore_entry(entry)

    merged = load_config(config)
    formats = sorted(target.format.value for target in merged.profiles["test"].targets)
    assert formats == ["cursor", "hermes"]
    assert (hermes / "demo" / "SKILL.md").is_file()


def test_restore_uninstalled_copy_adds_its_profile_and_target_back(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_profiles_config(
        tmp_path,
        {
            "test": {
                "source": {"format": "generic", "path": "src"},
                "targets": [{"format": "hermes", "path": "tgt"}],
                "watch": True,
                "validate": True,
            },
            "other": {
                "source": {"format": "generic", "path": "other-src"},
                "targets": [{"format": "cursor", "path": "other-tgt"}],
                "watch": True,
                "validate": True,
            },
        },
    )
    run_sync(profile_name="test", config_path=config)
    saved_text = config.read_text(encoding="utf-8")

    result = CliRunner().invoke(
        main,
        [
            "uninstall",
            "--harness",
            "hermes",
            "--to-path",
            "tgt",
            "--config",
            "skill-bridge.yaml",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Dropped the uninstalled target" in result.output
    after_uninstall = load_config(config)
    assert set(after_uninstall.profiles) == {"other"}
    assert not (target / "demo").exists()
    entry = next(item for item in list_trash() if item.action == "uninstall")
    assert entry.config_snapshots == ((config, saved_text),)

    restore_entry(entry)

    merged = load_config(config)
    assert set(merged.profiles) == {"test", "other"}
    assert merged.default_profile == "test"
    assert [item.format.value for item in merged.profiles["test"].targets] == ["hermes"]
    assert os.path.realpath(
        merged.profiles["test"].targets[0].path
    ) == os.path.realpath(target)
    assert (target / "demo" / "SKILL.md").is_file()
    assert [item.format.value for item in merged.profiles["other"].targets] == [
        "cursor"
    ]


def test_restore_keeps_entry_when_existing_config_is_invalid(tmp_path):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_profiles_config(
        tmp_path,
        {
            "test": {
                "source": {"format": "generic", "path": str(source)},
                "targets": [{"format": "hermes", "path": str(target)}],
            }
        },
    )
    run_sync(config_path=config)
    removed = CliRunner().invoke(
        main, ["remove", "test", "--config", str(config), "--trash-copies"]
    )
    assert removed.exit_code == 0, removed.output
    entry = next(item for item in list_trash() if item.action == "remove")
    broken = "profiles: [unclosed\n"
    config.write_text(broken, encoding="utf-8")

    with pytest.raises(TrashError, match="could not merge the saved config"):
        restore_entry(entry)

    assert config.read_text(encoding="utf-8") == broken
    assert not (target / "demo").exists()
    assert [item.id for item in list_trash()] == [entry.id]


def test_restore_batch_checks_config_before_moving_any_copy(tmp_path):
    normal = write_skill(tmp_path / "normal", "alpha")
    other = write_skill(tmp_path / "other", "beta")
    normal_entry = trash_copy(
        normal,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
    )
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("profiles: [unclosed\n", encoding="utf-8")
    bad_entry = snapshot_copy(
        other,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="test",
        config_snapshots=[(config, "profiles: {}\n")],
    )
    shutil.rmtree(other)

    with pytest.raises(TrashError, match="could not merge the saved config"):
        restore_entries([normal_entry, bad_entry])

    assert not normal.exists()
    assert not other.exists()
    assert sorted(item.id for item in list_trash()) == sorted(
        [normal_entry.id, bad_entry.id]
    )


def test_restore_refuses_a_saved_copy_missing_a_file(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    (source / "notes.txt").write_text("notes\n", encoding="utf-8")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    write_skill(source.parent, "demo", body="# New\n")
    (entry.copy_dir / "notes.txt").unlink()

    with pytest.raises(TrashError, match="incomplete or unreadable"):
        restore_entry(entry, force=True)

    assert "# New" in (source / "SKILL.md").read_text(encoding="utf-8")
    assert [item.id for item in list_trash()] == [entry.id]

    preview = CliRunner().invoke(main, ["restore", entry.id, "--force", "--dry-run"])
    assert preview.exit_code == 1
    assert "incomplete or unreadable" in preview.output


def test_restore_refuses_a_saved_file_that_changed_size(tmp_path):
    source = write_skill(tmp_path / "src", "demo", body="# Old and long\n")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="created by skill-bridge",
        action="uninstall",
    )
    (entry.copy_dir / "SKILL.md").write_text("short\n", encoding="utf-8")

    with pytest.raises(TrashError, match="does not match the saved copy"):
        restore_entry(entry)

    assert not source.exists()
    assert [item.id for item in list_trash()] == [entry.id]


def test_restore_checks_every_saved_copy_before_moving_one(tmp_path, monkeypatch):
    first = write_skill(tmp_path / "one", "alpha", body="# Alpha\n")
    second = write_skill(tmp_path / "two", "beta", body="# Beta\n")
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
    original = trash._read_copy_file
    bad = second_entry.copy_dir / "SKILL.md"

    def unreadable(path):
        if Path(path) == bad:
            raise PermissionError("denied")
        original(path)

    monkeypatch.setattr(trash, "_read_copy_file", unreadable)

    with pytest.raises(TrashError, match="could not read"):
        restore_entries([first_entry, second_entry])

    assert not first.exists()
    assert not second.exists()
    assert sorted(item.id for item in list_trash()) == sorted(
        [first_entry.id, second_entry.id]
    )

    with pytest.raises(TrashError, match="could not read"):
        restore_entry(second_entry)


def test_restore_refuses_a_changed_saved_file_entry(tmp_path):
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("original: true\n", encoding="utf-8")
    entry = snapshot_file(config, target_format="config", reason="test")
    config.write_text("current: true\n", encoding="utf-8")
    entry.copy_dir.write_text("tampered\n", encoding="utf-8")

    with pytest.raises(TrashError, match="does not match the saved copy"):
        restore_entry(entry, force=True)

    assert config.read_text(encoding="utf-8") == "current: true\n"
    assert [item.id for item in list_trash()] == [entry.id]


def test_trash_list_shows_usage_against_the_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "5")
    monkeypatch.setenv(TRASH_MAX_BYTES_ENV, "1MiB")
    for name in ("one", "two"):
        trash_copy(
            write_skill(tmp_path / "src", name, generated=True),
            target_format=AgentFormat.HERMES,
            reason="test",
            action="uninstall",
        )
    size = trash_size()
    runner = CliRunner()

    listed = runner.invoke(main, ["trash", "list"])
    assert listed.exit_code == 0, listed.output
    assert (
        f"Using {cli._format_bytes(size)} of 1.0 MiB, 2 of 5 entries." in listed.output
    )

    restored_list = runner.invoke(main, ["restore"])
    assert restored_list.exit_code == 0, restored_list.output
    assert "2 of 5 entries." in restored_list.output

    listed_json = runner.invoke(main, ["trash", "list", "--json"])
    assert listed_json.exit_code == 0, listed_json.output
    summary = json.loads(listed_json.output)["summary"]
    assert summary == {
        "entries": 2,
        "size-bytes": size,
        "max-bytes": 1024 * 1024,
        "max-entries": 5,
        "over-limit": False,
    }


def test_trash_list_shows_usage_when_empty(monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "7")
    monkeypatch.delenv(TRASH_MAX_BYTES_ENV, raising=False)

    listed = CliRunner().invoke(main, ["trash", "list"])
    assert listed.exit_code == 0, listed.output
    assert "Trash is empty." in listed.output
    assert "Using 0 B of 100.0 MiB, 0 of 7 entries." in listed.output


def test_trash_list_shows_damaged_entries_and_prune_removes_them(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    damaged = trash_root() / "broken-entry"
    (damaged / COPY_DIRNAME).mkdir(parents=True)
    (damaged / META_FILENAME).write_text("{not json", encoding="utf-8")
    runner = CliRunner()

    listed = runner.invoke(main, ["trash", "list"])
    assert listed.exit_code == 0, listed.output
    assert "broken-entry" in listed.output
    assert "damaged" in listed.output

    listed_json = runner.invoke(main, ["trash", "list", "--json"])
    document = json.loads(listed_json.output)
    assert document["damaged-entries"] == [
        {
            "id": "broken-entry",
            "reason": "metadata or copy is missing or unreadable",
        }
    ]

    preview = runner.invoke(main, ["trash", "prune", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "broken-entry" in preview.output
    assert damaged.exists()

    pruned = runner.invoke(main, ["trash", "prune"])
    assert pruned.exit_code == 0, pruned.output
    assert "broken-entry" in pruned.output
    assert not damaged.exists()


def test_trash_verify_reports_good_and_damaged_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = write_skill(tmp_path / "src", "demo")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="uninstall",
    )
    runner = CliRunner()

    good = runner.invoke(main, ["trash", "verify"])
    assert good.exit_code == 0, good.output
    assert "all are complete and readable" in good.output

    (entry.copy_dir / "SKILL.md").unlink()
    bad = runner.invoke(main, ["trash", "verify"])
    assert bad.exit_code == 1
    assert "damaged" in bad.output
    assert entry.id in bad.output

    bad_json = runner.invoke(main, ["trash", "verify", "--json"])
    assert bad_json.exit_code == 1
    document = json.loads(bad_json.output)
    assert document["ok"] is False
    assert document["checked"] == 1
    assert document["problems"][0]["id"] == entry.id


def test_trash_list_warns_when_over_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    monkeypatch.setenv(TRASH_MAX_AGE_ENV, "3650d")
    for name in ("one", "two"):
        trash_copy(
            write_skill(tmp_path / "src", name, generated=True),
            target_format=AgentFormat.HERMES,
            reason="test",
            action="uninstall",
        )
    monkeypatch.setenv(TRASH_MAX_ENTRIES_ENV, "1")
    runner = CliRunner()

    listed = runner.invoke(main, ["trash", "list"])
    assert listed.exit_code == 0, listed.output
    assert "Trash is over its limit" in listed.output

    listed_json = runner.invoke(main, ["trash", "list", "--json"])
    document = json.loads(listed_json.output)
    assert document["summary"]["over-limit"] is True


def test_restore_to_another_path_skips_original_and_config(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = write_skill(tmp_path / "src", "demo", body="# Old\n")
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("current-config\n", encoding="utf-8")
    entry = snapshot_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="uninstall",
        action="uninstall",
        config_snapshots=[(config, "snapshot-config\n")],
    )
    shutil.rmtree(source)
    config.write_text("new-config\n", encoding="utf-8")
    target = tmp_path / "recovered"
    runner = CliRunner()

    preview = runner.invoke(
        main, ["restore", entry.id, "--to", str(target), "--dry-run"]
    )
    assert preview.exit_code == 0, preview.output
    assert str(target) in preview.output
    assert not target.exists()

    restored = runner.invoke(main, ["restore", entry.id, "--to", str(target)])
    assert restored.exit_code == 0, restored.output
    assert "# Old" in (target / "SKILL.md").read_text(encoding="utf-8")
    assert config.read_text(encoding="utf-8") == "new-config\n"
    assert not source.exists()
    assert list_trash() == []

    other = write_skill(tmp_path / "src2", "demo", body="# Other\n")
    second = trash_copy(
        other,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="uninstall",
    )
    occupied = tmp_path / "occupied.txt"
    occupied.write_text("occupied\n", encoding="utf-8")
    refused = runner.invoke(main, ["restore", second.id, "--to", str(occupied)])
    assert refused.exit_code == 1
    assert "already exists" in refused.output
    forced = runner.invoke(
        main, ["restore", second.id, "--to", str(occupied), "--force"]
    )
    assert forced.exit_code == 0, forced.output
    assert "# Other" in (occupied / "SKILL.md").read_text(encoding="utf-8")
    saved = list_trash()
    assert len(saved) == 1
    assert saved[0].kind == "file"
    assert saved[0].copy_dir.read_text(encoding="utf-8") == "occupied\n"

    bad = runner.invoke(main, ["restore", "--all", "--to", str(target)])
    assert bad.exit_code == 2


def test_trash_list_shows_size_of_each_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    source = write_skill(tmp_path / "src", "demo")
    entry = trash_copy(
        source,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="uninstall",
    )
    runner = CliRunner()

    listed = runner.invoke(main, ["trash", "list"])
    assert listed.exit_code == 0, listed.output
    assert cli._format_bytes(trash_entry_size(entry)) in listed.output

    listed_json = runner.invoke(main, ["trash", "list", "--json"])
    document = json.loads(listed_json.output)
    assert document["entries"][0]["size-bytes"] == trash_entry_size(entry)


def test_trash_list_filters_by_skill_action_and_age(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    monkeypatch.setenv(TRASH_MAX_AGE_ENV, "3650d")
    old = datetime.now(timezone.utc) - timedelta(days=40)
    for name, action in (("alpha", "sync"), ("beta", "uninstall")):
        source = write_skill(tmp_path / name, name, generated=True)
        entry = trash_copy(
            source,
            target_format=AgentFormat.HERMES,
            reason="test",
            action=action,
        )
        if name == "alpha":
            _set_trashed_at(entry, old)
    runner = CliRunner()

    by_skill = runner.invoke(main, ["trash", "list", "--skill", "beta"])
    assert by_skill.exit_code == 0, by_skill.output
    assert "beta (hermes)" in by_skill.output
    assert "alpha (hermes)" not in by_skill.output

    by_action = runner.invoke(main, ["trash", "list", "--action", "sync"])
    assert "alpha (hermes)" in by_action.output
    assert "beta (hermes)" not in by_action.output

    by_age = runner.invoke(main, ["trash", "list", "--older-than", "30d"])
    assert "alpha (hermes)" in by_age.output
    assert "beta (hermes)" not in by_age.output

    listed_json = runner.invoke(main, ["trash", "list", "--skill", "beta", "--json"])
    document = json.loads(listed_json.output)
    assert [row["skill"] for row in document["entries"]] == ["beta"]

    bad = runner.invoke(main, ["trash", "list", "--older-than", "nope"])
    assert bad.exit_code == 2


def test_trash_pin_and_unpin_accept_several_ids_and_json(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    entries = []
    for name in ("one", "two"):
        entries.append(
            trash_copy(
                write_skill(tmp_path / "src", name, generated=True),
                target_format=AgentFormat.HERMES,
                reason="test",
                action="uninstall",
            )
        )
    runner = CliRunner()

    pinned = runner.invoke(main, ["trash", "pin", entries[0].id, entries[1].id])
    assert pinned.exit_code == 0, pinned.output
    assert all(entry.pinned for entry in list_trash())

    pinned_json = runner.invoke(main, ["trash", "pin", entries[0].id, "--json"])
    document = json.loads(pinned_json.output)
    assert document["action"] == "pinned"
    assert document["entries"][0]["pinned"] is True

    unpinned = runner.invoke(
        main,
        ["trash", "unpin", entries[0].id, entries[1].id, "--json"],
    )
    assert unpinned.exit_code == 0, unpinned.output
    document = json.loads(unpinned.output)
    assert document["action"] == "unpinned"
    assert all("pinned" not in row for row in document["entries"])
    assert not any(entry.pinned for entry in list_trash())


def test_restore_batch_reports_what_was_restored_before_a_failure(
    tmp_path, monkeypatch
):
    first = write_skill(tmp_path / "one", "alpha")
    second = write_skill(tmp_path / "two", "beta")
    first_entry = trash_copy(
        first,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="uninstall",
    )
    second_entry = trash_copy(
        second,
        target_format=AgentFormat.HERMES,
        reason="test",
        action="uninstall",
    )
    original = trash._create_restore_staging
    calls: list[Path] = []

    def fail_second(destination):
        calls.append(destination)
        if len(calls) == 2:
            raise OSError("no space")
        return original(destination)

    monkeypatch.setattr(trash, "_create_restore_staging", fail_second)

    with pytest.raises(TrashError, match="Already restored") as excinfo:
        restore_entries([first_entry, second_entry])

    assert first_entry.id in str(excinfo.value)
    assert first.exists()
    assert not second.exists()
    assert [entry.id for entry in list_trash()] == [second_entry.id]


def test_trash_remove_deletes_one_entry_and_refuses_protected_without_force(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(cli.console, "width", 400)
    generated = trash_copy(
        write_skill(tmp_path / "src", "made", generated=True),
        target_format=AgentFormat.HERMES,
        reason="test",
        action="uninstall",
    )
    hand = trash_copy(
        write_skill(tmp_path / "src", "hand"),
        target_format=AgentFormat.HERMES,
        reason="test",
        action="uninstall",
    )
    runner = CliRunner()

    refused = runner.invoke(main, ["trash", "remove", hand.id])
    assert refused.exit_code == 1
    assert "protected" in refused.output
    assert {entry.id for entry in list_trash()} == {generated.id, hand.id}

    removed = runner.invoke(main, ["trash", "remove", generated.id])
    assert removed.exit_code == 0, removed.output
    assert "removed" in removed.output
    assert [entry.id for entry in list_trash()] == [hand.id]

    removed_json = runner.invoke(
        main, ["trash", "remove", hand.id, "--force", "--json"]
    )
    assert removed_json.exit_code == 0, removed_json.output
    assert json.loads(removed_json.output)["action"] == "remove"
    assert list_trash() == []
