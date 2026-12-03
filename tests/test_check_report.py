"""The numbered document `lint --json` and `validate --json` write.

CI reads these findings to annotate a pull request, so each one has to name the
file and the line that is wrong, and the schema has to describe the document
exactly. These tests pin both, plus the `--schema` flag that promises them.
"""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from skill_bridge import checks
from skill_bridge.cli import main
from skill_bridge.converter import convert_skill
from skill_bridge.models import AgentFormat

GOOD = (
    "---\n"
    "name: demo\n"
    "description: Demo skill for the check report tests.\n"
    "---\n\n"
    "# Demo\n\n"
    "Body paragraph.\n"
)

#: `name:` is on line 2, so a finding about it has a line to point at.
BROKEN = "---\nname: Broken\n---\n\n# Broken\n\nBody paragraph.\n"

#: A short description is a warning; `description:` sits on line 3.
SHORT = (
    "---\n"
    "name: demo\n"
    "description: Too short.\n"
    "---\n\n"
    "# Demo\n\n"
    "Body paragraph.\n"
)

#: `allowed-tools:` sits on line 4 and Codex cannot express it.
LOSSY = (
    "---\n"
    "name: rich\n"
    "description: A skill with fields Codex has no place for.\n"
    "allowed-tools: Read Grep\n"
    "---\n\n"
    "# Rich\n"
)

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "boolean": bool,
    "null": type(None),
}


def validate(value, schema: dict, path: str = "$") -> list[str]:
    """Check a value against the subset of JSON Schema these schemas use.

    Small on purpose, like the doctor one: pulling in a validator library to
    test our own schema would hide the part worth reading, which is whether the
    document still matches the contract we publish.
    """
    errors: list[str] = []
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: expected {schema['const']!r}, got {value!r}")
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} is not one of {schema['enum']}")
    expected = schema.get("type")
    if expected is not None:
        names = expected if isinstance(expected, list) else [expected]
        if not any(
            isinstance(value, _TYPES[name])
            and not (name != "boolean" and isinstance(value, bool))
            for name in names
        ):
            errors.append(f"{path}: {value!r} is not {expected}")
    minimum = schema.get("minimum")
    if minimum is not None and isinstance(value, int) and value < minimum:
        errors.append(f"{path}: {value} is below {minimum}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}: missing {key!r}")
        properties = schema.get("properties", {})
        for key, item in value.items():
            if key in properties:
                errors += validate(item, properties[key], f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                errors.append(f"{path}: unexpected {key!r}")
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            errors += validate(item, schema["items"], f"{path}[{index}]")
    return errors


def write_skill(root: Path, name: str, text: str) -> Path:
    skill = root / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(text, encoding="utf-8")
    return skill


def hermes_copy(tmp_path: Path) -> Path:
    source = write_skill(tmp_path / "src", "demo", GOOD)
    return convert_skill(source, AgentFormat.HERMES, tmp_path / "tgt").output_dir


def run(*args: str):
    return CliRunner().invoke(main, list(args))


def as_document(result) -> dict:
    assert result.exit_code in (0, 1), result.output
    return json.loads(result.output)


def test_lint_json_is_the_document_the_schema_describes(tmp_path):
    copy = hermes_copy(tmp_path)

    document = as_document(run("lint", str(copy), "--json"))

    assert validate(document, checks.schema()) == []
    assert document["command"] == "lint"
    assert document["checked"] == 1
    assert document["failed"] == 0
    assert document["counts"] == {checks.ERROR: 0, checks.WARNING: 0, checks.LOSSY: 0}
    assert document["findings"] == []


def test_a_lint_finding_points_at_the_line_it_is_about(tmp_path):
    copy = hermes_copy(tmp_path)
    # The folder no longer matches the frontmatter, which is a warning about
    # the `name:` key — line 2 of SKILL.md.
    renamed = copy.parent / "other"
    copy.rename(renamed)

    document = as_document(run("lint", str(renamed), "--json"))

    assert validate(document, checks.schema()) == []
    finding = document["findings"][0]
    assert finding["rule"] == "name"
    assert finding["level"] == checks.WARNING
    assert finding["line"] == 2
    assert Path(finding["file"]).name == "SKILL.md"
    assert Path(finding["file"]).is_file()


def test_a_copy_without_a_marker_is_a_finding_in_a_tree(tmp_path):
    hermes_copy(tmp_path)
    write_skill(tmp_path / "tgt", "handmade", GOOD)

    document = as_document(run("lint", str(tmp_path / "tgt"), "--json"))

    assert validate(document, checks.schema()) == []
    assert document["checked"] == 2
    assert document["failed"] == 1
    assert document["counts"][checks.ERROR] == 1
    finding = document["findings"][0]
    assert finding["skill"] == "handmade"
    assert finding["rule"] == "marker"
    assert finding["target"] is None


def test_validate_json_is_the_document_the_schema_describes(tmp_path):
    write_skill(tmp_path / "skills", "demo", GOOD)
    write_skill(tmp_path / "skills", "broken", BROKEN)

    result = run("validate", str(tmp_path / "skills"), "--json")

    document = as_document(result)
    assert result.exit_code == 1
    assert validate(document, checks.schema()) == []
    assert document["command"] == "validate"
    assert document["checked"] == 2
    assert document["failed"] == 1
    assert document["counts"][checks.ERROR] == 1


def test_a_validate_finding_points_at_the_field_it_is_about(tmp_path):
    # The folder matches `name:`, so the only finding is the short description.
    write_skill(tmp_path / "skills", "demo", SHORT)

    document = as_document(run("validate", str(tmp_path / "skills"), "--json"))

    assert validate(document, checks.schema()) == []
    assert document["failed"] == 0
    finding = document["findings"][0]
    assert finding["rule"] == "description"
    assert finding["level"] == checks.WARNING
    assert finding["line"] == 3
    assert Path(finding["file"]).name == "SKILL.md"


def test_a_lossy_field_is_its_own_level_at_its_own_line(tmp_path):
    write_skill(tmp_path / "skills", "rich", LOSSY)

    document = as_document(
        run("validate", str(tmp_path / "skills"), "--harness", "codex", "--json")
    )

    assert validate(document, checks.schema()) == []
    assert document["counts"] == {checks.ERROR: 0, checks.WARNING: 0, checks.LOSSY: 1}
    finding = document["findings"][0]
    assert finding["level"] == checks.LOSSY
    assert finding["rule"] == "allowed-tools"
    assert finding["target"] == "codex"
    assert finding["line"] == 4


def test_failed_agrees_with_the_exit_code_when_lossy_fails(tmp_path):
    write_skill(tmp_path / "skills", "rich", LOSSY)

    result = run(
        "validate",
        str(tmp_path / "skills"),
        "--harness",
        "codex",
        "--fail-on-lossy",
        "--json",
    )

    document = as_document(result)
    assert result.exit_code == 1
    assert validate(document, checks.schema()) == []
    assert document["counts"][checks.LOSSY] == 1
    # The exit code fails the copy, so the document says one copy failed too.
    assert document["failed"] == 1


def test_a_lossy_copy_is_not_a_failure_without_the_flag(tmp_path):
    write_skill(tmp_path / "skills", "rich", LOSSY)

    result = run("validate", str(tmp_path / "skills"), "--harness", "codex", "--json")

    document = as_document(result)
    assert result.exit_code == 0
    assert document["counts"][checks.LOSSY] == 1
    assert document["failed"] == 0


def test_the_schema_names_the_version_and_both_commands():
    schema = checks.schema()

    assert schema["properties"]["report-version"]["const"] == checks.REPORT_VERSION
    assert schema["$id"].endswith(f":{checks.REPORT_VERSION}")
    assert schema["properties"]["command"]["enum"] == ["lint", "validate"]
    assert schema["properties"]["findings"]["items"]["properties"]["line"] == {
        "type": "integer",
        "minimum": 1,
    }


def test_schema_needs_no_skill_and_prints_only_json(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # nothing to validate or lint here

    for command in ("lint", "validate"):
        result = run(command, "--schema")

        assert result.exit_code == 0, result.output
        document = json.loads(result.output)
        assert document["$schema"].startswith("https://json-schema.org/")
        assert document["properties"]["report-version"]["const"] == (
            checks.REPORT_VERSION
        )
