"""`lint` over a directory: every copy, each against its own marker.

`lint` used to take one copy, so a folder `convert` or `install` wrote could
only be checked one skill at a time. These tests pin the per-copy lines, the
summary, and the exit code a tree run gives.
"""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from skill_bridge.cli import main
from skill_bridge.converter import convert_skill
from skill_bridge.models import AgentFormat

SOURCE = (
    "---\n"
    "name: demo\n"
    "description: Demo skill for the tree lint tests.\n"
    "---\n\n"
    "# Demo\n\n"
    "Body paragraph.\n"
)


def write_skill(root: Path, name: str, text: str) -> Path:
    skill = root / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(text, encoding="utf-8")
    return skill


def hermes_copy(tmp_path: Path) -> Path:
    """A converted copy, with the marker and the sections Hermes reads."""
    source = write_skill(tmp_path / "src", "demo", SOURCE)
    result = convert_skill(source, AgentFormat.HERMES, tmp_path / "tgt")
    return result.output_dir


def run(*args: str):
    return CliRunner().invoke(main, ["lint", *args])


def test_a_tree_is_linted_copy_by_copy(tmp_path):
    hermes_copy(tmp_path)

    result = run(str(tmp_path / "tgt"))

    assert result.exit_code == 0, result.output
    assert "OK demo is what hermes expects" in result.output
    assert "1 copy(ies) checked, 0 failed" in result.output


def test_a_copy_without_a_marker_is_named_and_fails(tmp_path):
    hermes_copy(tmp_path)
    # A hand-written skill has no marker to say which harness reads it; the
    # other copy beside it must still be reported.
    write_skill(tmp_path / "tgt", "handmade", SOURCE)

    result = run(str(tmp_path / "tgt"))

    assert result.exit_code == 1, result.output
    assert "handmade: no provenance marker" in result.output
    assert "2 copy(ies) checked, 1 failed" in result.output


def test_a_tree_names_the_copy_the_harness_will_not_read(tmp_path):
    copy = hermes_copy(tmp_path)
    text = (copy / "SKILL.md").read_text(encoding="utf-8")
    (copy / "SKILL.md").write_text(
        text.split("## When to Use")[0], encoding="utf-8"
    )

    result = run(str(tmp_path / "tgt"))

    assert result.exit_code == 1, result.output
    assert "ERROR demo: sections:" in result.output
    assert "1 copy(ies) checked, 1 failed" in result.output


def test_one_copy_keeps_the_one_line_report(tmp_path):
    copy = hermes_copy(tmp_path)

    result = run(str(copy))

    assert result.exit_code == 0, result.output
    assert "OK demo is what hermes expects" in result.output
    assert "copy(ies) checked" not in result.output


def test_a_tree_with_no_skills_names_the_path(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()

    result = run(str(empty))

    assert result.exit_code == 1, result.output
    assert "No SKILL.md files found under" in result.output


def test_matrix_still_takes_one_skill_directory(tmp_path):
    hermes_copy(tmp_path)

    result = run("--matrix", str(tmp_path / "tgt"))

    assert result.exit_code == 2, result.output
    assert "pass a skill directory" in result.output
