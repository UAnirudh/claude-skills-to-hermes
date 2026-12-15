"""Listing and settling merge conflicts between harnesses."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge import cli
from skill_bridge.cli import main
from skill_bridge.config import SkillLocation, SyncProfile, load_config
from skill_bridge.conflicts import ConflictResolutionError, resolve_text
from skill_bridge.doctor import diagnose
from skill_bridge.locking import lock_path
from skill_bridge.models import AgentFormat
from skill_bridge.provenance import bless_marker, read_marker
from skill_bridge.sync import sync_profile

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

HOLDER = """
import sys, time
from pathlib import Path
from skill_bridge.locking import exclusive_run

with exclusive_run(Path(sys.argv[1]), wait=0):
    print("ready", flush=True)
    time.sleep(60)
"""


def _edit(path: Path, old: str, new: str, seen_at: int) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")
    os.utime(path, ns=(seen_at, seen_at))


def conflicted_project(tmp_path: Path, *names: str) -> tuple[Path, Path, Path]:
    """A profile where two harnesses hold one skill a merge left conflicted."""
    claude, hermes = tmp_path / "claude", tmp_path / "hermes"
    origin = tmp_path / "origin"
    for name in names or ("demo",):
        source = origin / name
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(SKILL.format(name=name), encoding="utf-8")
    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin),
        targets=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
    )
    sync_profile(profile)
    for name in names or ("demo",):
        _edit(
            hermes / name / "SKILL.md",
            "First paragraph of the body.",
            "First paragraph, Hermes' version.",
            _EARLY,
        )
        _edit(
            hermes / name / "SKILL.md",
            "Third paragraph of the body.",
            "Third paragraph, Hermes' edit.",
            _EARLY,
        )
        _edit(
            claude / name / "SKILL.md",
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


def _targets(config: Path):
    return load_config(config).get_profile("test").targets


def _texts(claude: Path, hermes: Path, name: str = "demo") -> list[str]:
    return [
        (root / name / "SKILL.md").read_text(encoding="utf-8")
        for root in (claude, hermes)
    ]


def _hold_lock(path: Path) -> subprocess.Popen:
    process = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(path)],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready"
    return process


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    process.wait(timeout=30)
    if process.stdout is not None:
        process.stdout.close()


def test_conflicts_lists_each_copy_with_the_harnesses_that_disagree(
    tmp_path, monkeypatch
):
    config, claude, hermes = conflicted_project(tmp_path)
    monkeypatch.setattr(cli.console, "width", 400)

    result = CliRunner().invoke(main, ["conflicts", "--config", str(config)])

    assert result.exit_code == 0, result.output
    assert "Unresolved merge conflicts" in result.output
    assert "2 conflicted copy(ies)" in result.output
    assert "demo (claude-code)" in result.output
    assert "demo (hermes)" in result.output
    assert str(claude / "demo") in result.output
    assert str(hermes / "demo") in result.output
    assert "SKILL.md (line" in result.output
    assert "claude-code vs hermes" in result.output
    assert "--keep <harness>" in result.output


def test_conflicts_says_when_there_are_none(tmp_path):
    source = tmp_path / "src"
    (source / "clean").mkdir(parents=True)
    (source / "clean" / "SKILL.md").write_text(
        SKILL.format(name="clean"), encoding="utf-8"
    )
    target = tmp_path / "tgt"
    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=source),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=target)],
    )
    sync_profile(profile)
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
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(main, ["conflicts", "--config", str(config)])

    assert result.exit_code == 0, result.output
    assert "No merge conflicts." in result.output


def test_keep_one_harness_side_keeps_its_edits_and_the_clean_merge(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--keep", "claude-code"]
    )

    assert result.exit_code == 0, result.output
    assert "Resolved 2 copy(ies)" in result.output
    for text in _texts(claude, hermes):
        assert "<<<<<<<" not in text
        assert "Claude's version" in text
        assert "Hermes' version" not in text
        # Hermes' edit outside the conflict came through the merge.
        assert "Third paragraph, Hermes' edit." in text
    assert diagnose(_targets(config)).clean
    for root in (claude, hermes):
        marker = read_marker(root / "demo")
        assert marker["local-changes"] is True
        assert marker["accepted-at"]


def test_keep_the_other_harness_side(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--keep", "hermes"]
    )

    assert result.exit_code == 0, result.output
    for text in _texts(claude, hermes):
        assert "<<<<<<<" not in text
        assert "Hermes' version" in text
        assert "Claude's version" not in text
        assert "Third paragraph, Hermes' edit." in text
    assert diagnose(_targets(config)).clean


def test_keep_merge_keeps_both_sides_without_markers(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--keep-merge"]
    )

    assert result.exit_code == 0, result.output
    assert "kept both sides" in result.output
    for text in _texts(claude, hermes):
        assert "<<<<<<<" not in text
        assert "=======" not in text
        assert ">>>>>>>" not in text
        assert "Claude's version" in text
        assert "Hermes' version" in text
        assert text.index("Claude's version") < text.index("Hermes' version")
        assert "Third paragraph, Hermes' edit." in text
    assert diagnose(_targets(config)).clean


def test_a_harness_not_on_either_side_fails_and_writes_nothing(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)
    before = _texts(claude, hermes)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--keep", "codex"]
    )

    assert result.exit_code == 1
    assert "not one of the sides" in result.output
    assert "claude-code vs hermes" in result.output
    assert _texts(claude, hermes) == before


def test_a_bad_side_in_one_file_leaves_every_file_untouched(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)
    notes = claude / "demo" / "notes.md"
    notes.write_text(
        "<<<<<<< codex\nleft\n=======\nright\n>>>>>>> hermes\n", encoding="utf-8"
    )
    before = _texts(claude, hermes)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--keep", "claude-code"]
    )

    assert result.exit_code == 1
    assert _texts(claude, hermes) == before
    assert "<<<<<<< codex" in notes.read_text(encoding="utf-8")


def test_accept_blesses_copies_whose_markers_were_removed_by_hand(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)
    edited: list[bytes] = []
    for root in (claude, hermes):
        path = root / "demo" / "SKILL.md"
        resolved = resolve_text(path.read_bytes(), keep="claude-code")
        path.write_bytes(resolved)
        edited.append(resolved)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--accept"]
    )

    assert result.exit_code == 0, result.output
    assert "Accepted 2 copy(ies)" in result.output
    assert [
        (root / "demo" / "SKILL.md").read_bytes() for root in (claude, hermes)
    ] == edited
    assert diagnose(_targets(config)).clean


def test_accept_refuses_while_markers_remain(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)
    before = _texts(claude, hermes)

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--accept"]
    )

    assert result.exit_code == 1
    assert "Markers are still present" in result.output
    assert _texts(claude, hermes) == before


def test_accept_says_nothing_to_accept_when_no_copy_is_resolved(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)
    for root in (claude, hermes):
        path = root / "demo" / "SKILL.md"
        path.write_bytes(resolve_text(path.read_bytes(), keep="claude-code"))
    assert (
        CliRunner()
        .invoke(main, ["conflicts", "--config", str(config), "--accept"])
        .exit_code
        == 0
    )

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--accept"]
    )

    assert result.exit_code == 0, result.output
    assert "Nothing to accept." in result.output


def test_one_skill_can_be_resolved_alone(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path, "one", "two")
    assert "one" in str(claude / "one")

    result = CliRunner().invoke(
        main,
        [
            "conflicts",
            "--config",
            str(config),
            "--skill",
            "one",
            "--keep",
            "hermes",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Resolved 2 copy(ies)" in result.output
    assert "<<<<<<<" not in (claude / "one" / "SKILL.md").read_text(encoding="utf-8")
    assert "Hermes' version" in (claude / "one" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for root in (claude, hermes):
        assert "<<<<<<<" in (root / "two" / "SKILL.md").read_text(encoding="utf-8")


def test_conflicts_accepts_no_more_than_one_action(tmp_path):
    config, _, _ = conflicted_project(tmp_path)

    result = CliRunner().invoke(
        main,
        ["conflicts", "--config", str(config), "--keep-merge", "--accept"],
    )

    assert result.exit_code == 2
    assert "Use one of --keep, --keep-merge or --accept" in result.output


def test_resolving_takes_the_profile_lock(tmp_path):
    config, claude, hermes = conflicted_project(tmp_path)
    before = _texts(claude, hermes)
    holder = _hold_lock(lock_path(config))
    try:
        result = CliRunner().invoke(
            main,
            [
                "conflicts",
                "--config",
                str(config),
                "--keep",
                "claude-code",
                "--lock-timeout",
                "0",
            ],
        )
    finally:
        _stop(holder)

    assert result.exit_code == 1
    assert "another skill-bridge run" in result.output
    assert _texts(claude, hermes) == before


def test_accept_survives_a_marker_block_removed_from_a_copy(tmp_path):
    """A manual edit that only deletes markers is accepted as the result."""
    config, claude, hermes = conflicted_project(tmp_path)
    path = claude / "demo" / "SKILL.md"
    path.write_bytes(resolve_text(path.read_bytes(), keep="hermes"))
    # Still conflicted in the other copy: accepting the profile waits.
    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--accept"]
    )
    assert result.exit_code == 1
    assert "demo (hermes)" in result.output
    # Once the other copy is fixed too, both are accepted together.
    hermes_path = hermes / "demo" / "SKILL.md"
    hermes_path.write_bytes(resolve_text(hermes_path.read_bytes(), keep="hermes"))
    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--accept"]
    )
    assert result.exit_code == 0, result.output
    assert diagnose(_targets(config)).clean


def test_resolve_text_keeps_windows_line_endings_and_fenced_examples():
    data = (
        b"intro\r\n\r\n"
        b"```\r\n"
        b"<<<<<<< example\r\n"
        b"shown, not a conflict\r\n"
        b"=======\r\n"
        b"guide\r\n"
        b">>>>>>> example\r\n"
        b"```\r\n\r\n"
        b"<<<<<<< claude-code\r\n"
        b"ours\r\n"
        b"=======\r\n"
        b"theirs\r\n"
        b">>>>>>> hermes\r\n"
    )

    kept = resolve_text(data, keep="claude-code")
    assert kept == (
        b"intro\r\n\r\n"
        b"```\r\n"
        b"<<<<<<< example\r\n"
        b"shown, not a conflict\r\n"
        b"=======\r\n"
        b"guide\r\n"
        b">>>>>>> example\r\n"
        b"```\r\n\r\n"
        b"ours\r\n"
    )
    both = resolve_text(data, keep_merge=True)
    assert both.endswith(b"ours\r\ntheirs\r\n")
    assert b"<<<<<<< example" in both


def test_resolve_text_reports_an_unclosed_block():
    with pytest.raises(ConflictResolutionError):
        resolve_text(
            b"<<<<<<< claude-code\nleft\n=======\nright\n",
            keep="claude-code",
        )


def test_pending_accept_finder_ignores_other_hand_edits(tmp_path):
    """A hand edit outside a merge is left to `skill-bridge accept`."""
    source = tmp_path / "src"
    (source / "demo").mkdir(parents=True)
    (source / "demo" / "SKILL.md").write_text(
        SKILL.format(name="demo"), encoding="utf-8"
    )
    target = tmp_path / "tgt"
    profile = SyncProfile(
        name="test",
        source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=source),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=target)],
    )
    sync_profile(profile)
    copy = target / "demo" / "SKILL.md"
    copy.write_text(
        copy.read_text(encoding="utf-8") + "\nHand edit.\n", encoding="utf-8"
    )
    bless_marker(target / "demo", source=source / "demo")
    copy.write_text(
        copy.read_text(encoding="utf-8") + "\nAnother hand edit.\n", encoding="utf-8"
    )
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
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["conflicts", "--config", str(config), "--accept"]
    )

    assert result.exit_code == 0, result.output
    assert "Nothing to accept." in result.output
