"""The document `lint --json` and `validate --json` write.

`doctor` reports a whole profile; these two report the skills under one path.
They share a shape and a ``report-version``, described by :func:`schema`, so a
CI job annotates both the same way: every finding names the copy it is about,
the file, and the line that is wrong.

The line is found from the copy's own ``SKILL.md``: a finding about a
frontmatter key sits on that key, one about the body sits where the body starts,
and anything else points at line 1 rather than guessing.
"""

from __future__ import annotations

import re
from pathlib import Path

#: Version of the `lint --json` / `validate --json` document. Bumped whenever a
#: consumer could notice a change: a field removed or renamed, a type changed, a
#: new required field. Adding an optional field does not need a bump.
REPORT_VERSION = 1

ERROR = "error"
WARNING = "warning"
#: A field a harness cannot express: reported, but only `--fail-on-lossy` fails.
LOSSY = "lossy"
LEVELS = (ERROR, WARNING, LOSSY)

#: The commands that write this document.
COMMANDS = ("lint", "validate")

SKILL_FILE = "SKILL.md"

_KEY = re.compile(r"^([A-Za-z0-9_.-]+):")

#: Rules about the body rather than a frontmatter key: they point at its start.
BODY_RULES = {"body", "sections"}


def skill_file(skill_dir: Path) -> Path:
    """The ``SKILL.md`` a finding about this copy belongs in."""
    return Path(skill_dir) / SKILL_FILE


def line_map(text: str) -> tuple[dict[str, int], int]:
    """Frontmatter key -> its 1-based line, and the line the body starts on.

    Only top-level keys are mapped: a rule about ``metadata.hermes`` falls back
    to the ``metadata`` line, which is the block that holds it.
    """
    keys: dict[str, int] = {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return keys, 1
    for index, line in enumerate(lines[1:], start=2):
        if line.strip() == "---":
            return keys, index + 1
        match = _KEY.match(line)
        if match:
            keys.setdefault(match.group(1), index)
    return keys, 1


def line_for(rule: str, keys: dict[str, int], body_start: int) -> int:
    """The line a rule points at, given the copy's frontmatter keys."""
    if rule in keys:
        return keys[rule]
    if rule in BODY_RULES:
        return body_start
    return keys.get(rule.split(".")[0], 1)


def locate(skill_dir: Path, rule: str) -> tuple[Path, int]:
    """The file and line a finding about *rule* points at in one copy."""
    path = skill_file(skill_dir)
    try:
        keys, body_start = line_map(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return path, 1
    return path, line_for(rule, keys, body_start)


def finding(
    *,
    level: str,
    rule: str,
    skill: str,
    target: str | None,
    path: Path,
    file: Path,
    line: int,
    message: str,
) -> dict[str, object]:
    """One finding as a document, with the file and line a CI system annotates."""
    return {
        "level": level,
        "rule": rule,
        "skill": skill,
        "target": target,
        "path": str(path),
        "file": str(file),
        "line": line if line > 0 else 1,
        "message": message,
    }


def document(
    *,
    command: str,
    path: Path,
    checked: int,
    failed: int,
    findings: list[dict[str, object]],
) -> dict[str, object]:
    """The whole machine-readable report for one run.

    ``failed`` is the run's verdict, which the exit code repeats: a copy that
    failed the check, so a job reading the document and one reading the exit
    code agree even when `--fail-on-lossy` makes a lossy copy fail.
    """
    return {
        "report-version": REPORT_VERSION,
        "command": command,
        "path": str(path),
        "checked": checked,
        "failed": failed,
        "counts": {
            level: sum(1 for item in findings if item["level"] == level)
            for level in LEVELS
        },
        "findings": findings,
    }


def schema() -> dict[str, object]:
    """The JSON Schema of the document both commands write.

    Written out rather than derived, because its readers are other people's CI
    scripts: a schema is documentation first and a validator second. The
    contract is ``report-version``; the tests keep the two in step.
    """
    count = {"type": "integer", "minimum": 0}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"urn:skill-bridge:check-report:{REPORT_VERSION}",
        "title": f"skill-bridge lint/validate report, version {REPORT_VERSION}",
        "type": "object",
        "required": [
            "report-version",
            "command",
            "path",
            "checked",
            "failed",
            "counts",
            "findings",
        ],
        "properties": {
            "report-version": {"const": REPORT_VERSION},
            "command": {"enum": list(COMMANDS)},
            "path": {"type": "string"},
            "checked": count,
            "failed": count,
            "counts": {
                "type": "object",
                "additionalProperties": False,
                "required": list(LEVELS),
                "properties": {level: count for level in LEVELS},
            },
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "level",
                        "rule",
                        "skill",
                        "target",
                        "path",
                        "file",
                        "line",
                        "message",
                    ],
                    "properties": {
                        "level": {"enum": list(LEVELS)},
                        "rule": {"type": "string"},
                        "skill": {"type": "string"},
                        "target": {"type": ["string", "null"]},
                        "path": {"type": "string"},
                        "file": {"type": "string"},
                        "line": {"type": "integer", "minimum": 1},
                        "message": {"type": "string"},
                    },
                },
            },
        },
    }
