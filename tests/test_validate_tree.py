"""`validate` over a directory: every skill is checked, and named.

A whole import is many copies, so checking one at a time is not a gate. These
tests pin the document a tree run prints and the exit code that makes it
usable in CI.
"""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from skill_bridge.cli import main

#: A valid skill: the description is long enough that it is not a warning.
GOOD = (
    "---\n"
    "name: demo\n"
    "description: Demo skill for the tree validation tests.\n"
    "---\n\n"
    "# Demo\n\n"
    "Body paragraph.\n"
)

#: A skill name must be lowercase alphanumeric, so this copy is invalid.
BROKEN = "---\nname: Broken\n---\n\n# Broken\n\nBody paragraph.\n"

LOSSY = (
    "---\n"
    "name: rich\n"
    "description: A skill with fields Codex has no place for.\n"
    "allowed-tools: Read Grep\n"
    "---\n\n"
    "# Rich\n"
)


def write_skill(root: Path, name: str, text: str) -> Path:
    skill = root / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(text, encoding="utf-8")
    return skill


def run(*args: str):
    return CliRunner().invoke(main, ["validate", *args])


def test_a_tree_is_checked_skill_by_skill(tmp_path):
    write_skill(tmp_path / "skills", "demo", GOOD)
    write_skill(tmp_path / "skills", "broken", BROKEN)

    result = run(str(tmp_path / "skills"))

    assert result.exit_code == 1, result.output
    # Each line names the copy it is about: "ERROR description: ..." would
    # not say which one of the copies needs a fix.
    assert "OK demo: Skill is valid" in result.output
    assert "ERROR broken: name:" in result.output
    assert "lowercase alphanumeric" in result.output
    assert "2 skill(s) checked, 1 invalid" in result.output


def test_a_clean_tree_exits_zero_and_says_nothing_failed(tmp_path):
    write_skill(tmp_path / "skills", "demo", GOOD)

    result = run(str(tmp_path / "skills"))

    assert result.exit_code == 0, result.output
    assert "OK demo: Skill is valid" in result.output
    assert "1 skill(s) checked, 0 invalid" in result.output


def test_one_skill_keeps_the_one_line_report(tmp_path):
    skill = write_skill(tmp_path, "demo", GOOD)

    result = run(str(skill))

    assert result.exit_code == 0, result.output
    assert "OK Skill is valid" in result.output
    assert "skill(s) checked" not in result.output


def test_a_tree_reports_lossy_fields_per_skill(tmp_path):
    write_skill(tmp_path / "skills", "rich", LOSSY)

    result = run(str(tmp_path / "skills"), "--harness", "codex")

    assert result.exit_code == 0, result.output
    assert "LOSSY rich: allowed-tools" in result.output
    # "Nothing lost" is a one-line verdict for one copy, not a line per copy.
    assert "Nothing lost" not in result.output


def test_a_tree_gates_on_a_lossy_field_only_when_asked(tmp_path):
    write_skill(tmp_path / "skills", "rich", LOSSY)

    result = run(
        str(tmp_path / "skills"), "--harness", "codex", "--fail-on-lossy"
    )

    assert result.exit_code == 1, result.output
    assert "LOSSY rich: allowed-tools" in result.output


def test_a_tree_with_no_skills_names_the_path(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()

    result = run(str(empty))

    assert result.exit_code == 1, result.output
    assert "No SKILL.md files found under" in result.output
