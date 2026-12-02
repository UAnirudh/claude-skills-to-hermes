"""Every line the CLI prints keeps somebody else's square brackets.

Rich reads ``[draft]`` in a printed string as a markup tag and drops it, so a
skill name, a path, a profile name or an exception message loses whatever
looks like a tag. Each of those is escaped where it is printed; this test is
the tripwire for the next ``console.print`` (or table cell) that forgets, so
the bug is caught here rather than by somebody whose skill is called
``notes [draft]``.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from skill_bridge import cli

CLI = Path(cli.__file__).resolve()

#: Values a print line may interpolate as they are: lists and counts this
#: module builds itself (``names are ``len()`` results or our own literals``).
#: Free text from a file is a field access, which is exactly what the
#: tripwire below is about.
SAFE_NAMES = {
    "ARROW",
    "OK",
    "WARN",
    "action",
    "all_choice",
    "checked",
    "color",
    "colour",
    "count",
    "dirs",
    "drift",
    "errors",
    "failed",
    "hint",
    "index",
    "kept",
    "label",
    "loc",
    "mark",
    "name",
    "shared",
    "state",
    "status",
    "style",
    "summary",
    "title",
    "total",
    "verb",
    "warnings",
    "where",
}

#: Fields a print line may interpolate as they are: a count, an enum value,
#: or one of the two level words the validator uses.
SAFE_FIELDS = {
    "action",
    "checked",
    "conversions",
    "edited",
    "files",
    "level",
    "lossy",
    "pruned",
    "refreshed",
    "value",
}

#: Calls that turn any value into safe text, or that are a number.
SAFE_CALLS = ("escape(", "len(", ".join(", "is_bridge_generated(", "counts[")

#: Calls that only pick a word or a number out of our own values.
SAFE_SUFFIXES = (".capitalize()", ".selected()")


def interpolations(node: ast.expr) -> list[ast.expr]:
    """The expressions one printed argument puts into its line."""
    if isinstance(node, ast.JoinedStr):
        return [
            child.value
            for child in ast.walk(node)
            if isinstance(child, ast.FormattedValue)
        ]
    if isinstance(node, ast.BinOp):
        return interpolations(node.left) + interpolations(node.right)
    return [node]


def is_safe(segment: str, expression: ast.expr) -> bool:
    """Whether one interpolated value could carry a bracket into the markup."""
    # Our own literal text: the only brackets in it are the styling tags we
    # wrote, and a literal is never another writer's text.
    if isinstance(expression, ast.Constant):
        return True
    if any(call in segment for call in SAFE_CALLS):
        return True
    if segment.endswith(SAFE_SUFFIXES):
        return True
    # A plain name is one of our own words or a count; anything read from a
    # skill, a path or a config is a field access and has to be escaped.
    if isinstance(expression, ast.Name):
        return True
    if isinstance(expression, ast.Attribute) and expression.attr in SAFE_FIELDS:
        return True
    return False


def unsafe_expressions(source: str) -> list[str]:
    """The values a print line interpolates without escaping, by line."""
    offenders: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr not in (
            "print",
            "add_row",
        ):
            continue
        for argument in node.args:
            for expression in interpolations(argument):
                segment = ast.get_source_segment(source, expression)
                if segment is not None and is_safe(segment, expression):
                    continue
                offenders.append(
                    f"line {expression.lineno}: "
                    f"{(ast.get_source_segment(source, expression) or '').strip()}"
                )
    return offenders


def test_a_new_print_line_cannot_swallow_brackets():
    offenders = unsafe_expressions(CLI.read_text(encoding="utf-8"))

    assert offenders == [], (
        "escape() the value these lines interpolate, or add it to SAFE_NAMES "
        "when it is our own markup or a count:\n" + "\n".join(offenders)
    )


@pytest.mark.parametrize(
    "line",
    [
        'console.print(f"{skill.name}")',
        'console.print(f"  {r.skill_name} was skipped")',
        'console.print(f"{prof.name} has no git sources")',
        'table.add_row(fmt.value, exporter.default_output_subdir)',
    ],
)
def test_the_tripwire_catches_data_a_print_line_does_not_escape(line):
    assert unsafe_expressions(line) != []


@pytest.mark.parametrize(
    "line",
    [
        'console.print(f"[bold]Done:[/bold] {len(results)}")',
        'console.print(f"{OK} {escape(str(path))}")',
        'console.print(f"{WARN} Left {kept} skill(s) alone")',
        'table.add_row(fmt.value, escape(exporter.display_name))',
    ],
)
def test_the_tripwire_leaves_escaped_values_and_our_own_words_alone(line):
    assert unsafe_expressions(line) == []
