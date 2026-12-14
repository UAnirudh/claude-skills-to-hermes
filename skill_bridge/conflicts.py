"""Unresolved merge conflict markers in a skill copy.

`sync --merge` writes both sides between git's markers where two harnesses
disagreed, and then fingerprints the copy as written. Nothing removes those
markers but a person, and until they do the copy must not travel: converting it
into another harness would copy one unresolved conflict everywhere.

Both `doctor` and `sync` read markers through this module, so the scan they
agree on is one definition. A whole ``<<<<<<<`` / ``=======`` / ``>>>>>>>`` run
in that order, outside a fenced code block, is what counts: a skill that merely
documents the markers in an example is prose, not a merge somebody has to
finish.
"""

from __future__ import annotations

from pathlib import Path

from skill_bridge.provenance import tree_files

#: git's markers as `merge_trees` writes them: the opener and closer carry the
#: side they come from, and the middle line is bare.
CONFLICT_OPEN = b"<<<<<<< "
CONFLICT_MIDDLE = b"======="
CONFLICT_CLOSE = b">>>>>>> "


def conflict_files(skill_dir: Path) -> list[tuple[str, int]]:
    """Files in a copy that still carry markers, with the first marker's line."""
    files = tree_files(skill_dir) or {}
    found: list[tuple[str, int]] = []
    for name, data in files.items():
        if b"\0" in data:
            continue  # binary: nothing to resolve in it
        opener = separator = None
        fenced = False
        for number, line in enumerate(data.splitlines(), start=1):
            if line.lstrip().startswith((b"```", b"~~~")):
                fenced = not fenced
                continue
            if fenced:
                continue
            if opener is None:
                if line.startswith(CONFLICT_OPEN):
                    opener = number
            elif separator is None:
                if line.rstrip() == CONFLICT_MIDDLE:
                    separator = number
            elif line.startswith(CONFLICT_CLOSE):
                found.append((name, opener))
                break
    return found


def describe_conflicts(found: list[tuple[str, int]]) -> str:
    """``SKILL.md (line 4), notes.md (line 9)`` for a list of marker sites."""
    return ", ".join(f"{name} (line {line})" for name, line in found)
