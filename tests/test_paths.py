"""`paths` prints a value a script reads back, so it must not be wrapped.

`$(skill-bridge paths opencode)` has to be the whole path. Rich wraps text at
the console width, which split a long install path across two lines and handed
the caller a path with a newline inside it.
"""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from skill_bridge.agent_paths import resolve_skill_path
from skill_bridge.cli import main
from skill_bridge.models import AgentFormat


def long_home(monkeypatch, tmp_path: Path) -> Path:
    """A home directory whose install path is wider than an 80-column console."""
    home = tmp_path / ("home-" + "x" * 60)
    home.mkdir()
    # Python reads USERPROFILE on Windows and HOME everywhere else.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def test_a_long_path_is_printed_on_one_line(monkeypatch, tmp_path):
    long_home(monkeypatch, tmp_path)

    result = CliRunner().invoke(main, ["paths", "opencode"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        str(resolve_skill_path(AgentFormat.OPENCODE, scope="global"))
    ]


def test_both_scopes_are_one_labelled_line_each(monkeypatch, tmp_path):
    long_home(monkeypatch, tmp_path)

    result = CliRunner().invoke(main, ["paths", "opencode", "--scope", "both"])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        f"global: {resolve_skill_path(AgentFormat.OPENCODE, scope='global')}",
        f"project: {resolve_skill_path(AgentFormat.OPENCODE, scope='project')}",
    ]
