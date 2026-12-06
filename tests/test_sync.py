import os
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge.agent_paths import global_skill_root, resolve_skill_path
from skill_bridge.cli import main
from skill_bridge.config import (
    SkillLocation,
    SyncProfile,
    auto_import_config,
    init_config_interactive,
    load_config,
    save_config,
)
from skill_bridge.converter import DuplicateDestinationsError
from skill_bridge.models import AgentFormat
from skill_bridge.provenance import (
    MARKER_FILENAME,
    read_marker,
    tree_hash,
    write_marker,
)
from skill_bridge.sync import (
    _edited_since_generated,
    _written_since_marker,
    newest_copy,
    prefer_harness,
    reverse_convert,
    sync_profile,
)


def test_global_paths():
    p = global_skill_root(AgentFormat.CLAUDE_CODE)
    assert p.name == "skills"
    assert ".claude" in str(p)


def test_resolve_custom_path(tmp_path):
    custom = tmp_path / "my-skills"
    custom.mkdir()
    resolved = resolve_skill_path(AgentFormat.HERMES, override=custom)
    assert resolved == custom.resolve()


def test_init_and_save_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = init_config_interactive(
        source_format=AgentFormat.CODEX,
        target_formats=[AgentFormat.CLAUDE_CODE],
    )
    path = save_config(cfg, tmp_path / "skill-bridge.yaml")
    loaded = load_config(path)
    assert loaded.default_profile == "default"
    assert loaded.profiles["default"].source.format == AgentFormat.CODEX
    assert len(loaded.profiles["default"].targets) == 1


def test_sync_profile(tmp_path):
    src = tmp_path / "source" / "demo-skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: Demo skill for sync tests.\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    tgt = tmp_path / "target"

    from skill_bridge.config import SkillLocation, SyncProfile

    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.GENERIC, path=tmp_path / "source", scope="custom"),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=tgt, scope="custom")],
    )
    results = sync_profile(profile)
    assert len(results) == 1
    assert (tgt / "demo-skill" / "SKILL.md").is_file()


def test_sync_skill_matches_the_frontmatter_slug(tmp_path):
    """A skill is named by its frontmatter, not by its folder."""
    src = tmp_path / "source" / "My Fancy Skill"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: my-fancy-skill\ndescription: Folder and name differ here.\n---\n\n# Fancy\n",
        encoding="utf-8",
    )
    target = tmp_path / "target"

    from skill_bridge.config import SkillLocation, SyncProfile

    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.GENERIC, path=tmp_path / "source"),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=target)],
    )

    results = sync_profile(profile, skill_name="my-fancy-skill")

    assert [r.skill_name for r in results] == ["my-fancy-skill"]
    assert (target / "my-fancy-skill" / "SKILL.md").is_file()


def test_sync_dry_run_names_the_folder_the_copy_lands_in(tmp_path):
    """A dry run reports the folder a real run writes, not the source folder."""
    src = tmp_path / "source" / "old-folder"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: new-name\ndescription: The folder was renamed here.\n---\n\n# New\n",
        encoding="utf-8",
    )
    target = tmp_path / "target"
    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.GENERIC, path=tmp_path / "source"),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=target)],
    )

    planned = sync_profile(profile, dry_run=True)

    assert [r.output_dir for r in planned] == [target / "new-name"]
    assert [r.skill_name for r in planned] == ["new-name"]
    assert not target.exists()

    written = sync_profile(profile)

    assert [r.output_dir for r in written] == [r.output_dir for r in planned]
    assert (target / "new-name" / "SKILL.md").is_file()
    assert not (target / "old-folder").exists()


def test_sync_notes_name_a_skill_by_its_frontmatter_name(tmp_path):
    """A note names a skill as the run reports it, not as its folder does."""
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    _write_copy(
        claude,
        "fancy-stuff",
        "claude copy",
        seen_at=_LATER,
        skill_name="my-fancy-skill",
    )
    _write_copy(
        hermes,
        "fancy-stuff",
        "hermes copy",
        seen_at=_EARLY,
        skill_name="my-fancy-skill",
    )
    target = tmp_path / "target"
    profile = SyncProfile(
        name="test",
        sources=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
        targets=[SkillLocation(format=AgentFormat.CODEX, path=target)],
    )

    results = sync_profile(profile)

    assert [r.skill_name for r in results] == ["my-fancy-skill"]
    assert [r.output_dir for r in results] == [target / "my-fancy-skill"]
    notes = [w for r in results for w in r.warnings if "'my-fancy-skill'" in w]
    assert len(notes) == 1, notes
    assert "fancy-stuff" not in notes[0], notes[0]


def test_sync_unknown_skill_lists_the_sources(tmp_path):
    from skill_bridge.config import SkillLocation, SyncProfile

    src = tmp_path / "source" / "demo"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill for sync tests.\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.GENERIC, path=tmp_path / "source"),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=tmp_path / "target")],
    )

    with pytest.raises(FileNotFoundError, match="not found"):
        sync_profile(profile, skill_name="no-such-skill")


def test_reverse_convert_custom_paths(tmp_path):
    src_root = tmp_path / "hermes" / "skills" / "my-skill"
    src_root.mkdir(parents=True)
    (src_root / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: Test reverse conversion path.\n---\n\n# Skill\n",
        encoding="utf-8",
    )
    tgt_root = tmp_path / "claude" / "skills"

    results = reverse_convert(
        AgentFormat.HERMES,
        AgentFormat.CLAUDE_CODE,
        source_path=tmp_path / "hermes" / "skills",
        target_path=tgt_root,
    )
    assert len(results) == 1
    assert (tgt_root / "my-skill" / "SKILL.md").is_file()


#: Modification time of the copy that was not edited; the other is later.
_EARLY = 1_600_000_000_000_000_000
_LATER = _EARLY + 10_000_000_000


def _write_copy(
    root: Path,
    name: str,
    note: str,
    *,
    seen_at: int,
    skill_name: str | None = None,
) -> Path:
    """A skill whose SKILL.md says ``note`` and was modified at ``seen_at``.

    ``skill_name`` names the skill inside a folder of another name, which is what
    renaming either one of them leaves behind.
    """
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    path = skill_dir / "SKILL.md"
    path.write_text(
        f"---\nname: {skill_name or name}\ndescription: {note}\n---\n\n# {note}\n",
        encoding="utf-8",
    )
    os.utime(path, ns=(seen_at, seen_at))
    return skill_dir


def test_sync_refuses_two_skills_that_land_in_one_folder(tmp_path):
    src = tmp_path / "hermes"
    for folder in ("a", "b"):
        skill = src / folder
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: code-review\ndescription: One of two copies.\n---\n\n"
            f"# From {folder}\n",
            encoding="utf-8",
        )
    target = tmp_path / "codex"
    profile = SyncProfile(
        name="test",
        sources=[SkillLocation(format=AgentFormat.HERMES, path=src)],
        targets=[SkillLocation(format=AgentFormat.CODEX, path=target)],
    )

    # A copy is picked per directory name, so two directories naming one
    # skill both reach the target; the second would replace the first.
    with pytest.raises(DuplicateDestinationsError):
        sync_profile(profile)
    with pytest.raises(DuplicateDestinationsError):
        sync_profile(profile, dry_run=True)

    assert not target.exists()


def _duplicate_profile(
    tmp_path: Path, *, edited_in: str
) -> tuple[SyncProfile, Path]:
    """Two harnesses holding one skill name; ``edited_in`` was edited last."""
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    _write_copy(
        claude, "demo", "claude copy", seen_at=_EARLY if edited_in == "hermes" else _LATER
    )
    _write_copy(
        hermes, "demo", "hermes copy", seen_at=_EARLY if edited_in == "claude" else _LATER
    )
    target = tmp_path / "target"
    profile = SyncProfile(
        name="test",
        sources=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
        targets=[SkillLocation(format=AgentFormat.CODEX, path=target)],
    )
    return profile, target


def _synced_skill(target: Path) -> str:
    return (target / "demo" / "SKILL.md").read_text(encoding="utf-8")


def _edit_later(path: Path, text: str) -> None:
    """Write a file the way a person would: a moment after the sync wrote it."""
    path.write_text(text, encoding="utf-8")
    later = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(later, later))


def _edit_keeping_times(path: Path, text: str) -> None:
    """Write a file and put its old timestamp back, as some editors do."""
    seen_at = path.stat().st_mtime_ns
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(seen_at, seen_at))


def _mark_generated(skill_dir: Path, *, edited: bool = False) -> None:
    """Give a copy the marker a sync writes, and optionally edit it after."""
    write_marker(
        skill_dir,
        source_format=AgentFormat.CLAUDE_CODE,
        target_format=AgentFormat.CLAUDE_CODE,
        output_hash=tree_hash(skill_dir),
    )
    if edited:
        path = skill_dir / "SKILL.md"
        _edit_later(
            path, path.read_text(encoding="utf-8") + "\n## Edited\n"
        )


def _shared_generated_profile(
    tmp_path: Path, *, edited_in: str | None = None
) -> tuple[SyncProfile, Path]:
    """Two harnesses holding one skill that sync itself wrote."""
    profile, target = _duplicate_profile(tmp_path, edited_in=edited_in or "hermes")
    for location in profile.sources:
        _mark_generated(
            location.path / "demo", edited=location.path.name == edited_in
        )
    return profile, target


def test_the_most_recently_edited_copy_wins(tmp_path):
    profile, target = _duplicate_profile(tmp_path, edited_in="hermes")

    sync_profile(profile, pick=newest_copy)

    assert "hermes copy" in _synced_skill(target)


def test_an_untouched_generated_copy_does_not_beat_a_hand_edit(tmp_path):
    """--newest keeps the edit, not the newer timestamp of sync's own output."""
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    _write_copy(claude, "demo", "hand edited", seen_at=_EARLY)
    generated = _write_copy(hermes, "demo", "generated copy", seen_at=_LATER)
    write_marker(
        generated,
        source_format=AgentFormat.CLAUDE_CODE,
        target_format=AgentFormat.HERMES,
        output_hash=tree_hash(generated),
    )
    target = tmp_path / "target"
    profile = SyncProfile(
        name="test",
        sources=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
        targets=[SkillLocation(format=AgentFormat.CODEX, path=target)],
    )

    sync_profile(profile, pick=newest_copy)

    assert "hand edited" in _synced_skill(target)


def test_the_newest_choice_follows_a_later_edit(tmp_path):
    profile, target = _duplicate_profile(tmp_path, edited_in="hermes")
    _write_copy(tmp_path / "claude", "demo", "claude copy, edited again", seen_at=_LATER * 2)

    sync_profile(profile, pick=newest_copy)

    assert "edited again" in _synced_skill(target)


def test_newest_sees_an_edit_that_kept_the_file_times(tmp_path):
    """The choice goes by content, so a restored timestamp cannot lose an edit."""
    profile, target = _shared_generated_profile(tmp_path)
    entry = tmp_path / "hermes" / "demo" / "SKILL.md"
    _edit_keeping_times(entry, entry.read_text(encoding="utf-8") + "\n## Edited\n")

    sync_profile(profile, pick=newest_copy)

    assert "## Edited" in _synced_skill(target)


def test_newest_weighs_an_edit_outside_skill_md(tmp_path):
    """The copy written to last wins, even when its SKILL.md is the older one."""
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    _mark_generated(_write_copy(claude, "demo", "claude copy", seen_at=_EARLY))
    _mark_generated(_write_copy(hermes, "demo", "hermes copy", seen_at=_EARLY))
    profile = SyncProfile(
        name="test",
        sources=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
        targets=[SkillLocation(format=AgentFormat.CODEX, path=tmp_path / "target")],
    )

    # Both copies were edited after the sync wrote them: one in its entry file,
    # the other in a reference file, and later still.
    claude_entry = claude / "demo" / "SKILL.md"
    claude_entry.write_text(
        claude_entry.read_text(encoding="utf-8") + "\n## Edited\n", encoding="utf-8"
    )
    os.utime(claude_entry, ns=(_LATER, _LATER))
    hermes_reference = hermes / "demo" / "reference.md"
    hermes_reference.write_text("hand written\n", encoding="utf-8")
    os.utime(hermes_reference, ns=(_LATER + 5_000_000_000,) * 2)
    # SKILL.md's timestamp alone would hand this to the other copy.
    assert (hermes / "demo" / "SKILL.md").stat().st_mtime_ns < _LATER

    sync_profile(profile, pick=newest_copy)

    assert "hermes copy" in _synced_skill(profile.targets[0].path)


def test_prefer_takes_the_named_harness_even_when_it_is_older(tmp_path):
    profile, target = _duplicate_profile(tmp_path, edited_in="hermes")

    sync_profile(profile, pick=prefer_harness(AgentFormat.CLAUDE_CODE))

    assert "claude copy" in _synced_skill(target)


def test_without_a_choice_the_first_harness_still_wins(tmp_path):
    profile, target = _duplicate_profile(tmp_path, edited_in="hermes")

    sync_profile(profile)

    assert "claude copy" in _synced_skill(target)


def test_a_shared_name_with_no_edits_is_not_reported(tmp_path):
    """An --all profile shares every skill; equal copies are not news."""
    profile, _target = _shared_generated_profile(tmp_path)

    results = sync_profile(profile)

    assert results
    assert not [w for result in results for w in result.warnings if "'demo'" in w]


def test_a_copy_sync_just_wrote_does_not_look_edited(tmp_path):
    """What keeps the warning's timestamp gate out of every wide sync."""
    source = tmp_path / "source"
    _write_copy(source, "demo", "generated copy", seen_at=_EARLY)
    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=source),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=tmp_path / "target")],
    )

    sync_profile(profile)

    copy = tmp_path / "target" / "demo"
    assert not _written_since_marker(copy)
    assert not _edited_since_generated(copy)


def test_an_edit_losing_to_an_untouched_copy_is_reported(tmp_path):
    profile, _target = _shared_generated_profile(tmp_path, edited_in="hermes")

    results = sync_profile(profile)

    notes = [w for result in results for w in result.warnings if "'demo'" in w]
    assert len(notes) == 1, notes
    assert "was edited in hermes" in notes[0]
    assert "synced from claude-code" in notes[0]
    assert "sync --newest" in notes[0]


def test_two_edited_copies_are_not_chosen_between_in_silence(tmp_path):
    """A plain sync keeps one copy; the other harness's edit must not vanish."""
    profile, _target = _shared_generated_profile(tmp_path, edited_in="hermes")
    claude_entry = tmp_path / "claude" / "demo" / "SKILL.md"
    _edit_later(
        claude_entry,
        claude_entry.read_text(encoding="utf-8") + "\n## Edited in Claude\n",
    )

    results = sync_profile(profile)

    notes = [w for result in results for w in result.warnings if "'demo'" in w]
    assert len(notes) == 1, notes
    note = notes[0]
    assert "was edited in claude-code and hermes" in note, note
    assert "synced the claude-code copy" in note
    assert "edits in hermes were not combined" in note
    assert "sync --merge" in note


def test_an_edit_outside_skill_md_still_counts(tmp_path):
    """The edit check looks at the whole copy, not just its entry file."""
    profile, _target = _shared_generated_profile(tmp_path)
    _edit_later(tmp_path / "hermes" / "demo" / "reference.md", "hand written\n")

    results = sync_profile(profile)

    notes = [w for result in results for w in result.warnings if "'demo'" in w]
    assert len(notes) == 1, notes
    assert "was edited in hermes" in notes[0]


def test_a_choice_that_follows_the_edit_is_not_reported(tmp_path):
    profile, _target = _shared_generated_profile(tmp_path, edited_in="hermes")

    results = sync_profile(profile, pick=newest_copy)

    assert results
    assert not [w for result in results for w in result.warnings if "'demo'" in w]


def test_a_unique_skill_name_gets_no_duplicate_note(tmp_path):
    source = tmp_path / "source"
    _write_copy(source, "only-one", "the only copy", seen_at=_EARLY)
    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=source),
        targets=[
            SkillLocation(format=AgentFormat.HERMES, path=tmp_path / "target")
        ],
    )

    results = sync_profile(profile)

    assert results
    assert not [w for result in results for w in result.warnings if "'only-one'" in w]


def _replace_text(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, old
    path.write_text(text.replace(old, new), encoding="utf-8")


def _generated_copies(
    tmp_path: Path, *formats: AgentFormat
) -> tuple[SyncProfile, list[Path]]:
    """One origin skill converted into each format, plus a profile to merge them."""
    origin = tmp_path / "origin" / "demo"
    origin.mkdir(parents=True)
    (origin / "SKILL.md").write_text(
        "---\nname: demo\ndescription: origin copy\n---\n\n# Demo\n\n"
        "First paragraph of the body.\n\n"
        "Second paragraph of the body.\n\n"
        "Third paragraph of the body.\n",
        encoding="utf-8",
    )
    roots = [tmp_path / f"copy-{index}" for index in range(len(formats))]
    sync_profile(
        SyncProfile(
            name="origin",
            source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin.parent),
            targets=[
                SkillLocation(format=fmt, path=root)
                for fmt, root in zip(formats, roots)
            ],
        )
    )
    merge_profile = SyncProfile(
        name="merge",
        sources=[
            SkillLocation(format=fmt, path=root) for fmt, root in zip(formats, roots)
        ],
        targets=[SkillLocation(format=AgentFormat.CODEX, path=tmp_path / "out")],
    )
    return merge_profile, [root / "demo" for root in roots]


def test_merge_keeps_edits_from_both_copies(tmp_path):
    """Two edited copies survive together instead of one winning."""
    profile, (first, second) = _generated_copies(
        tmp_path, AgentFormat.CLAUDE_CODE, AgentFormat.CLAUDE_CODE
    )
    _replace_text(
        first / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, edited in the first harness.",
    )
    _replace_text(
        second / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, edited in the second harness.",
    )
    before = (tree_hash(first), tree_hash(second))

    sync_profile(profile, merge=True)

    synced = (tmp_path / "out" / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert "edited in the first harness" in synced
    assert "edited in the second harness" in synced
    assert "<<<<<<<" not in synced
    # The merge reads the copies; nothing was merged into a source directory.
    assert (tree_hash(first), tree_hash(second)) == before


def test_merge_writes_conflict_markers_and_says_where(tmp_path):
    profile, (first, second) = _generated_copies(
        tmp_path, AgentFormat.CLAUDE_CODE, AgentFormat.CLAUDE_CODE
    )
    _replace_text(
        first / "SKILL.md",
        "Second paragraph of the body.",
        "Second paragraph, as the first harness sees it.",
    )
    _replace_text(
        second / "SKILL.md",
        "Second paragraph of the body.",
        "Second paragraph, as the second harness sees it.",
    )

    results = sync_profile(profile, merge=True)

    synced = (tmp_path / "out" / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert "<<<<<<<" in synced and ">>>>>>>" in synced
    assert "=======" in synced
    assert "as the first harness sees it." in synced
    assert "as the second harness sees it." in synced
    notes = [w for result in results for w in result.warnings if "'demo'" in w]
    assert len(notes) == 1, notes
    assert "merged from" in notes[0]
    assert "conflict markers" in notes[0]


def test_merge_brings_a_copy_written_in_another_format_together(tmp_path):
    """Hermes and Claude Code write the same skill differently; merge anyway."""
    profile, (claude, hermes) = _generated_copies(
        tmp_path, AgentFormat.CLAUDE_CODE, AgentFormat.HERMES
    )
    _replace_text(
        claude / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, edited in Claude Code.",
    )
    _replace_text(
        hermes / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, edited in Hermes.",
    )

    sync_profile(profile, merge=True)

    synced = (tmp_path / "out" / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert "edited in Claude Code" in synced
    assert "edited in Hermes" in synced


def test_merge_without_a_baseline_keeps_the_edited_copy(tmp_path):
    """No recorded source means no ancestor: fall back to the newest copy."""
    profile, target = _shared_generated_profile(tmp_path, edited_in="hermes")

    sync_profile(profile, merge=True)

    assert "hermes copy" in _synced_skill(target)


def test_merge_says_which_copy_it_kept_when_it_cannot_combine(tmp_path):
    """Two edits and no merge must not be silent: name the winner and the loss."""
    profile, (claude, hermes) = _generated_copies(
        tmp_path, AgentFormat.CLAUDE_CODE, AgentFormat.HERMES
    )
    _replace_text(
        claude / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, edited in Claude Code.",
    )
    _replace_text(
        hermes / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, edited in Hermes.",
    )
    # Authored by hand: nothing says what these files came from, so this copy
    # has no common ancestor and the two edits cannot be combined.
    (hermes / MARKER_FILENAME).unlink()
    for path, seen_at in (
        (claude / "SKILL.md", _LATER),
        (hermes / "SKILL.md", _EARLY),
    ):
        os.utime(path, ns=(seen_at, seen_at))

    results = sync_profile(profile, merge=True)

    synced = (tmp_path / "out" / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert "edited in Claude Code" in synced
    assert "edited in Hermes" not in synced
    notes = [w for result in results for w in result.warnings if "'demo'" in w]
    assert len(notes) == 1, notes
    assert "could not be merged" in notes[0]
    assert "hermes has no recorded source" in notes[0]
    assert "kept the claude-code copy" in notes[0]
    assert "edits in hermes were not combined" in notes[0]


def _merge_conflicted_copies(tmp_path: Path) -> tuple[Path, Path]:
    """Two harness roots holding one skill that a merge left conflicted."""
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    origin = tmp_path / "origin" / "demo"
    origin.mkdir(parents=True)
    (origin / "SKILL.md").write_text(
        "---\nname: demo\ndescription: origin copy\n---\n\n# Demo\n\n"
        "First paragraph of the body.\n\n"
        "Third paragraph of the body.\n",
        encoding="utf-8",
    )
    sync_profile(
        SyncProfile(
            name="origin",
            source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin.parent),
            targets=[
                SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
                SkillLocation(format=AgentFormat.HERMES, path=hermes),
            ],
        )
    )
    _replace_text(
        claude / "demo" / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, Claude's version.",
    )
    _replace_text(
        hermes / "demo" / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, Hermes' version.",
    )
    sync_profile(
        SyncProfile(
            name="merge",
            sources=[
                SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
                SkillLocation(format=AgentFormat.HERMES, path=hermes),
            ],
            targets=[
                SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
                SkillLocation(format=AgentFormat.HERMES, path=hermes),
            ],
        ),
        merge=True,
    )
    for root in (claude, hermes):
        assert "<<<<<<<" in (root / "demo" / "SKILL.md").read_text(encoding="utf-8")
    return claude, hermes


def test_a_conflicted_copy_is_never_fanned_out_to_another_harness(tmp_path):
    """Sync must not copy one unresolved conflict into every other harness."""
    claude, hermes = _merge_conflicted_copies(tmp_path)
    profile = SyncProfile(
        name="fan-out",
        sources=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
        targets=[SkillLocation(format=AgentFormat.CODEX, path=tmp_path / "out")],
    )

    results = sync_profile(profile)

    assert not (tmp_path / "out" / "demo").exists()
    notes = [w for result in results for w in result.warnings if "'demo'" in w]
    assert len(notes) == 1, notes
    assert "conflict markers" in notes[0]
    assert "SKILL.md (line" in notes[0]
    # The copies were read only: neither lost its markers to a rewrite.
    for root in (claude, hermes):
        assert "<<<<<<<" in (root / "demo" / "SKILL.md").read_text(encoding="utf-8")


def test_a_resolved_copy_of_the_same_skill_is_preferred(tmp_path):
    """One clean copy is enough: sync reads it instead of refusing the skill."""
    claude, hermes = _merge_conflicted_copies(tmp_path)
    (hermes / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: resolved in hermes\n---\n\n# Demo\n\n"
        "First paragraph, resolved in Hermes.\n",
        encoding="utf-8",
    )
    profile = SyncProfile(
        name="fan-out",
        sources=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
        targets=[SkillLocation(format=AgentFormat.CODEX, path=tmp_path / "out")],
    )

    sync_profile(profile)

    synced = (tmp_path / "out" / "demo" / "SKILL.md").read_text(encoding="utf-8")
    assert "resolved in Hermes" in synced
    assert "<<<<<<<" not in synced


def test_cli_sync_reports_a_refused_copy_as_skipped(tmp_path):
    """Nothing was written, so nothing may say OK."""
    claude, hermes = _merge_conflicted_copies(tmp_path)
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "fan-out",
                "profiles": {
                    "fan-out": {
                        "sources": [
                            {"format": "claude-code", "path": str(claude)},
                            {"format": "hermes", "path": str(hermes)},
                        ],
                        "targets": [
                            {"format": "codex", "path": str(tmp_path / "out")}
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(main, ["sync", "--config", str(config)])

    assert result.exit_code == 0, result.output
    assert "demo -> codex (skipped)" in result.output
    assert "OK demo" not in result.output
    assert "conflict markers" in result.output
    assert "Synced 0 conversion(s)" in result.output
    assert "(1 skipped)" in result.output


def test_cli_sync_dry_run_reports_the_writes_without_writing(tmp_path):
    """A dry run names each write and leaves the harnesses alone."""
    source = tmp_path / "source"
    _write_copy(source, "demo", "only copy", seen_at=_EARLY)
    target = tmp_path / "target"
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "test",
                "profiles": {
                    "test": {
                        "source": {"format": "claude-code", "path": str(source)},
                        "targets": [{"format": "hermes", "path": str(target)}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["sync", "--config", str(config), "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    assert "Dry run: nothing is written" in result.output
    assert "would demo -> hermes" in result.output
    assert "description is very short" in result.output
    assert "Would write 1 conversion(s)" in result.output
    assert not (target / "demo").exists()

    # The same command without --dry-run still writes, so nothing was already
    # done behind the report.
    real = CliRunner().invoke(main, ["sync", "--config", str(config)])
    assert real.exit_code == 0, real.output
    assert (target / "demo" / "SKILL.md").is_file()


def test_cli_sync_dry_run_reports_the_warnings_a_real_run_would_print(tmp_path):
    """A dry run converts into a throwaway directory, so warnings are real."""
    demo = tmp_path / "source" / "demo"
    demo.mkdir(parents=True)
    (demo / "SKILL.md").write_text(
        "---\nname: demo\ndescription: short\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    target = tmp_path / "target"
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "test",
                "profiles": {
                    "test": {
                        "source": {"format": "claude-code", "path": str(demo.parent)},
                        "targets": [{"format": "hermes", "path": str(target)}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    validation = "description is very short"
    exporter = "Added '## When to Use' section (Hermes recommendation)"

    dry = CliRunner().invoke(
        main, ["sync", "--config", str(config), "--dry-run"]
    )

    assert dry.exit_code == 0, dry.output
    assert validation in dry.output
    assert exporter in dry.output
    assert not (target / "demo").exists()

    real = CliRunner().invoke(main, ["sync", "--config", str(config)])

    assert real.exit_code == 0, real.output
    assert validation in real.output
    assert exporter in real.output


def test_cli_sync_prints_the_level_of_each_warning(tmp_path):
    """A warning keeps its own ``[warning]`` level instead of losing it to markup."""
    demo = tmp_path / "source" / "demo"
    demo.mkdir(parents=True)
    (demo / "SKILL.md").write_text(
        "---\nname: demo\ndescription: short\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "test",
                "profiles": {
                    "test": {
                        "source": {"format": "claude-code", "path": str(demo.parent)},
                        "targets": [
                            {"format": "hermes", "path": str(tmp_path / "target")}
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(main, ["sync", "--config", str(config)])

    assert result.exit_code == 0, result.output
    assert (
        "[warning] description: description is very short" in result.output
    ), result.output


def test_cli_sync_dry_run_says_which_edit_it_would_drop(tmp_path):
    """A dry run reports a choice between two edited copies, and writes none."""
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    for root, name in ((claude, "claude"), (hermes, "hermes")):
        _write_copy(root, "demo", "generated copy", seen_at=_EARLY)
        _mark_generated(root / "demo")
        _edit_later(
            root / "demo" / "SKILL.md",
            (root / "demo" / "SKILL.md").read_text(encoding="utf-8")
            + f"\n## Edited in {name}\n",
        )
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
                            {"format": "codex", "path": str(tmp_path / "out")}
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["sync", "--config", str(config), "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    assert "was edited in claude-code and hermes" in result.output
    assert "synced the claude-code copy" in result.output
    assert "were not combined" in result.output
    assert "would demo -> codex" in result.output
    assert not (tmp_path / "out" / "demo").exists()


def test_cli_sync_dry_run_says_what_a_merge_would_combine(tmp_path):
    """--merge and --dry-run report the combination, and write none of it."""
    _profile, (first, second) = _generated_copies(
        tmp_path, AgentFormat.CLAUDE_CODE, AgentFormat.CLAUDE_CODE
    )
    _replace_text(
        first / "SKILL.md",
        "Second paragraph of the body.",
        "Second paragraph, as the first harness sees it.",
    )
    _replace_text(
        second / "SKILL.md",
        "Second paragraph of the body.",
        "Second paragraph, as the second harness sees it.",
    )
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "test",
                "profiles": {
                    "test": {
                        "sources": [
                            {"format": "claude-code", "path": str(first.parent)},
                            {"format": "claude-code", "path": str(second.parent)},
                        ],
                        "targets": [
                            {"format": "codex", "path": str(tmp_path / "out")}
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["sync", "--config", str(config), "--merge", "--dry-run"]
    )

    assert result.exit_code == 0, result.output
    assert "merged from" in result.output
    assert "conflict markers" in result.output
    assert "would demo -> codex" in result.output
    assert not (tmp_path / "out" / "demo").exists()
    # The merge read the copies: neither was rewritten.
    for copy in (first, second):
        assert "<<<<<<<" not in (copy / "SKILL.md").read_text(encoding="utf-8")


def test_a_resolved_conflict_is_merged_with_other_harness_edits(tmp_path):
    """Resolving a conflict must not write over another harness's edit."""
    origin = tmp_path / "origin" / "demo"
    origin.mkdir(parents=True)
    (origin / "SKILL.md").write_text(
        "---\nname: demo\ndescription: origin copy\n---\n\n# Demo\n\n"
        "First paragraph of the body.\n\n"
        "Third paragraph of the body.\n",
        encoding="utf-8",
    )
    roots = {name: tmp_path / name for name in ("claude", "hermes", "codex")}
    locations = [
        SkillLocation(format=AgentFormat.CLAUDE_CODE, path=root)
        for root in roots.values()
    ]
    sync_profile(
        SyncProfile(
            name="origin",
            source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin.parent),
            targets=locations,
        )
    )
    _replace_text(
        roots["claude"] / "demo" / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, Claude's version.",
    )
    _replace_text(
        roots["hermes"] / "demo" / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, Hermes' version.",
    )
    # A merge that conflicts: both harnesses now hold the same two sides.
    sync_profile(
        SyncProfile(
            name="merge", sources=locations[:2], targets=locations[:2]
        ),
        merge=True,
    )
    assert "<<<<<<<" in (roots["claude"] / "demo" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    # A third harness edits elsewhere, and the user resolves the conflict.
    _replace_text(
        roots["codex"] / "demo" / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, edited later in Codex.",
    )
    (roots["claude"] / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: origin copy\n---\n\n# Demo\n\n"
        "First paragraph, resolved in Claude Code.\n\n"
        "Third paragraph of the body.\n",
        encoding="utf-8",
    )

    sync_profile(SyncProfile(name="fan-out", sources=locations, targets=locations))

    for root in roots.values():
        synced = (root / "demo" / "SKILL.md").read_text(encoding="utf-8")
        assert "First paragraph, resolved in Claude Code." in synced
        assert "Third paragraph, edited later in Codex." in synced
        assert "<<<<<<<" not in synced


def test_a_plain_sync_says_it_combined_copies(tmp_path):
    """A merge nobody asked for must not pass for an ordinary fan-out."""
    _, (claude, hermes) = _generated_copies(
        tmp_path, AgentFormat.CLAUDE_CODE, AgentFormat.HERMES
    )
    locations = [
        SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude.parent),
        SkillLocation(format=AgentFormat.HERMES, path=hermes.parent),
    ]
    both = SyncProfile(name="both", sources=locations, targets=locations)
    _replace_text(
        claude / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, Claude's version.",
    )
    _replace_text(
        hermes / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, Hermes' version.",
    )
    # A clean merge leaves both copies saying a merge wrote them.
    sync_profile(both, merge=True)
    # Both harnesses edit again, so the next plain sync has two copies to combine.
    _replace_text(
        claude / "SKILL.md",
        "Second paragraph of the body.",
        "Second paragraph, later in Claude.",
    )
    _replace_text(
        hermes / "SKILL.md",
        "description: origin copy",
        "description: hermes after the merge",
    )

    results = sync_profile(both)

    notes = [w for result in results for w in result.warnings if "'demo'" in w]
    assert len(notes) == 1, notes
    note = notes[0]
    assert note.startswith("'demo' combined ")
    assert "claude-code" in note and "hermes" in note
    assert "without --merge" in note
    # It really combined them, rather than just saying it did.
    for skill_dir in (claude, hermes):
        synced = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        assert "Second paragraph, later in Claude." in synced
        assert "hermes after the merge" in synced
        assert "<<<<<<<" not in synced


def test_a_combined_note_names_the_scope_of_two_copies_of_one_format(tmp_path):
    """A project and a global copy of one harness are two copies, not one."""
    _, (project, global_copy) = _generated_copies(
        tmp_path, AgentFormat.CLAUDE_CODE, AgentFormat.CLAUDE_CODE
    )
    locations = [
        SkillLocation(
            format=AgentFormat.CLAUDE_CODE, path=project.parent, scope="project"
        ),
        SkillLocation(
            format=AgentFormat.CLAUDE_CODE, path=global_copy.parent, scope="global"
        ),
    ]
    both = SyncProfile(name="both", sources=locations, targets=locations)
    _replace_text(
        project / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, project's version.",
    )
    _replace_text(
        global_copy / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, global version.",
    )
    # A clean merge leaves both copies saying a merge wrote them.
    sync_profile(both, merge=True)
    # Both are edited again, so the plain sync has two copies to combine.
    _replace_text(
        project / "SKILL.md",
        "Second paragraph of the body.",
        "Second paragraph, later in project.",
    )
    _replace_text(
        global_copy / "SKILL.md",
        "description: origin copy",
        "description: global after the merge",
    )

    results = sync_profile(both)

    notes = [w for result in results for w in result.warnings if "'demo'" in w]
    assert len(notes) == 1, notes
    note = notes[0]
    assert "claude-code (project)" in note, note
    assert "claude-code (global)" in note, note
    assert "without --merge" in note


def test_a_merge_written_copy_alone_fans_out_without_merging(tmp_path):
    """Nothing else was edited, so the copy syncs plainly and writes no markers."""
    _, (claude, hermes) = _generated_copies(
        tmp_path, AgentFormat.CLAUDE_CODE, AgentFormat.CLAUDE_CODE
    )
    locations = [
        SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude.parent),
        SkillLocation(format=AgentFormat.CLAUDE_CODE, path=hermes.parent),
    ]
    both = SyncProfile(name="both", sources=locations, targets=locations)
    _replace_text(
        claude / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, Claude's version.",
    )
    _replace_text(
        hermes / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, Hermes' version.",
    )
    # A merge with nothing to resolve: both copies hold both edits, and each
    # marker says a merge wrote it.
    sync_profile(both, merge=True)
    assert read_marker(claude).get("local-changes")
    assert "<<<<<<<" not in (claude / "SKILL.md").read_text(encoding="utf-8")

    results = sync_profile(both)

    for skill_dir in (claude, hermes):
        synced = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        assert "Claude's version" in synced
        assert "Hermes' version" in synced
        assert "<<<<<<<" not in synced
    assert not [
        w for result in results for w in result.warnings if "could not be merged" in w
    ]
    # A plain sync wrote the second copy: a merge would have recorded itself.
    assert not read_marker(hermes).get("local-changes")


def test_merge_on_an_install_all_profile_rewrites_every_target(
    tmp_path, monkeypatch
):
    """With `sources: auto` the harness copies are targets, so both receive it."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr("skill_bridge.agent_paths.user_home", lambda: fake_home)
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    origin = tmp_path / "origin" / "demo"
    origin.mkdir(parents=True)
    (origin / "SKILL.md").write_text(
        "---\nname: demo\ndescription: origin copy\n---\n\n# Demo\n\n"
        "First paragraph of the body.\n\n"
        "Third paragraph of the body.\n",
        encoding="utf-8",
    )
    sync_profile(
        SyncProfile(
            name="origin",
            source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin.parent),
            targets=[
                SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
                SkillLocation(format=AgentFormat.HERMES, path=hermes),
            ],
        )
    )
    _replace_text(
        claude / "demo" / "SKILL.md",
        "First paragraph of the body.",
        "First paragraph, edited in Claude Code.",
    )
    _replace_text(
        hermes / "demo" / "SKILL.md",
        "Third paragraph of the body.",
        "Third paragraph, edited in Hermes.",
    )
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)
    assert profile.auto_sources  # install --all imports from the targets it writes

    sync_profile(profile, merge=True)

    for root in (claude, hermes):
        synced = (root / "demo" / "SKILL.md").read_text(encoding="utf-8")
        assert "edited in Claude Code" in synced
        assert "edited in Hermes" in synced
        assert "<<<<<<<" not in synced


def test_cli_sync_prefers_a_harness_and_can_follow_the_newest_edit(tmp_path):
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    _mark_generated(_write_copy(claude, "demo", "claude copy", seen_at=_EARLY))
    _mark_generated(
        _write_copy(hermes, "demo", "hermes copy", seen_at=_LATER), edited=True
    )
    target = tmp_path / "target"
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
                        "targets": [{"format": "codex", "path": str(target)}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    preferred = CliRunner().invoke(
        main, ["sync", "--config", str(config), "--prefer", "claude-code"]
    )
    assert preferred.exit_code == 0, preferred.output
    assert "claude copy" in _synced_skill(target)
    assert "was edited in hermes" in preferred.output

    newest = CliRunner().invoke(main, ["sync", "--config", str(config), "--newest"])
    assert newest.exit_code == 0, newest.output
    assert "hermes copy" in _synced_skill(target)

    both = CliRunner().invoke(
        main,
        ["sync", "--config", str(config), "--prefer", "hermes", "--newest"],
    )
    assert both.exit_code == 2
    assert "not both" in both.output


def test_cli_sync_all_profiles_syncs_each_profile(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    _write_copy(one, "from-one", "first profile", seen_at=_EARLY)
    _write_copy(two, "from-two", "second profile", seen_at=_EARLY)
    targets = {"one": tmp_path / "target-one", "two": tmp_path / "target-two"}
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "one",
                "profiles": {
                    name: {
                        "sources": [{"format": "claude-code", "path": str(root)}],
                        "targets": [
                            {"format": "hermes", "path": str(targets[name])}
                        ],
                    }
                    for name, root in (("one", one), ("two", two))
                },
            }
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["sync", "--config", str(config), "--all-profiles"]
    )

    assert result.exit_code == 0, result.output
    assert "Profile: one" in result.output
    assert "Profile: two" in result.output
    assert (targets["one"] / "from-one" / "SKILL.md").is_file()
    assert (targets["two"] / "from-two" / "SKILL.md").is_file()

    both = CliRunner().invoke(
        main, ["sync", "--config", str(config), "--profile", "one", "--all-profiles"]
    )
    assert both.exit_code == 2
    assert "not both" in both.output


def test_cli_sync_merge_is_its_own_choice(tmp_path):
    source = tmp_path / "source"
    _write_copy(source, "demo", "only copy", seen_at=_EARLY)
    target = tmp_path / "target"
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "test",
                "profiles": {
                    "test": {
                        "source": {"format": "claude-code", "path": str(source)},
                        "targets": [{"format": "hermes", "path": str(target)}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(main, ["sync", "--config", str(config), "--merge"])

    assert result.exit_code == 0, result.output
    assert (target / "demo" / "SKILL.md").is_file()

    both = CliRunner().invoke(main, ["sync", "--merge", "--newest"])
    assert both.exit_code == 2
    assert "not more than one" in both.output


def test_cli_sync_all_profiles_finishes_the_rest_when_one_fails(tmp_path):
    good = tmp_path / "good"
    _write_copy(good, "kept", "good profile", seen_at=_EARLY)
    target_good = tmp_path / "target-good"
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "broken",
                "profiles": {
                    "broken": {
                        "sources": [
                            {
                                "format": "claude-code",
                                "path": str(tmp_path / "missing"),
                            }
                        ],
                        "targets": [
                            {"format": "hermes", "path": str(tmp_path / "t1")}
                        ],
                    },
                    "good": {
                        "sources": [{"format": "claude-code", "path": str(good)}],
                        "targets": [
                            {"format": "hermes", "path": str(target_good)}
                        ],
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["sync", "--config", str(config), "--all-profiles"]
    )

    assert result.exit_code == 1, result.output
    assert (target_good / "kept" / "SKILL.md").is_file()
