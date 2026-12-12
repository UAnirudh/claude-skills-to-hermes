"""The CLI's own printers and helpers, on the input a normal run never gives.

`test_cli_commands.py` drives the commands. These call the printers and
resolvers directly, because the branches below are the "something odd
happened" side of one message: a plan with copies still waiting for a fetch, a
repair that could only report lossy fields, a picker that rejects what was
typed. Branch coverage showed none of them ever ran.
"""

from __future__ import annotations

import json
import runpy
import sys
import warnings
from pathlib import Path

import pytest

from skill_bridge import cli
from skill_bridge.adopt import AdoptItem, AdoptReport
from skill_bridge.config import SyncProfile
from skill_bridge.doctor import DoctorReport, RepairResult
from skill_bridge.models import AgentFormat
from skill_bridge.prune import RemovalItem, RemovalPlan


def removal(tmp_path: Path, name: str = "demo") -> RemovalItem:
    return RemovalItem(
        skill_dir=tmp_path / name,
        target_format=AgentFormat.HERMES,
        target_root=tmp_path,
        source_path=None,
        reason="source gone",
    )


def test_a_copy_waiting_for_its_repository_is_named_before_nothing_to_remove(
    tmp_path, capsys
):
    plan = RemovalPlan(pending=[tmp_path / "checkout"])

    cli._print_removals(
        plan,
        [],
        dry_run=False,
        action="remove",
        dry_run_action="would remove",
    )

    printed = capsys.readouterr().out
    assert "wait for a repository that is not checked out" in printed
    assert "Nothing to remove." in printed


def test_a_removal_that_found_the_copy_changed_says_it_was_kept(tmp_path, capsys):
    plan = RemovalPlan(items=[removal(tmp_path)])

    cli._print_removals(
        plan,
        [],
        dry_run=False,
        action="remove",
        dry_run_action="would remove",
    )

    printed = capsys.readouterr().out
    assert "Removed 0 skill(s)" in printed
    assert "1 skill(s) changed while planning and were kept" in printed


def test_a_repair_that_could_only_report_lossy_fields_says_so(capsys):
    cli._print_repair(RepairResult(lossy=3), DoctorReport())

    printed = capsys.readouterr().out
    assert "Left 3 lossy finding(s) alone" in printed
    assert "No drift left." in printed


def test_an_adopt_dry_run_says_nothing_was_written(tmp_path, capsys):
    item = AdoptItem(
        skill_name="demo",
        source_format=AgentFormat.CLAUDE_CODE,
        source_dir=tmp_path / "src" / "demo",
        destination=tmp_path / "tgt" / "demo",
        action="import",
    )
    report = AdoptReport(
        target_format=AgentFormat.HERMES,
        target_root=tmp_path / "tgt",
        items=[item],
    )

    cli._print_adopt(report, dry_run=True)

    printed = capsys.readouterr().out
    assert "Would import 1 skill(s)" in printed
    assert "Dry run: nothing written" in printed


def test_a_terminal_without_isatty_is_not_asked_a_question(monkeypatch):
    monkeypatch.setattr(cli.sys, "stdin", object())

    assert cli._can_prompt() is False


def test_the_picker_repeats_until_a_number_it_knows(monkeypatch, capsys):
    detected = {
        AgentFormat.CLAUDE_CODE: Path("claude"),
        AgentFormat.HERMES: Path("hermes"),
    }
    answers = iter(["x", "9", "3"])
    monkeypatch.setattr(cli.click, "prompt", lambda *args, **kwargs: next(answers))

    picked = cli._prompt_for_harness(detected)

    assert picked == [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    assert "Enter a number 1-3, or 'all'." in capsys.readouterr().out


def test_an_unreadable_config_has_no_auto_import_profile(tmp_path):
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("[unclosed\n", encoding="utf-8")

    assert cli._existing_auto_import(config) is None


def test_one_detected_harness_is_the_install_target(monkeypatch):
    detected = {AgentFormat.HERMES: Path("hermes")}
    monkeypatch.setattr(cli, "_detected_harnesses", lambda scopes: detected)

    assert cli._resolve_install_targets(None, False, None) == [AgentFormat.HERMES]


def test_install_falls_back_to_the_profile_a_config_names(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_detected_harnesses", lambda scopes: {})
    monkeypatch.setattr(cli, "_can_prompt", lambda: False)

    # The named config's profile targets nothing, so the search moves on.
    named = tmp_path / "elsewhere.yaml"
    named.write_text(
        "default_profile: empty\n"
        "profiles:\n"
        "  empty:\n"
        "    source: {format: generic, path: /nowhere}\n"
        "    targets: []\n",
        encoding="utf-8",
    )
    source = tmp_path / "src"
    source.mkdir()
    (tmp_path / "skill-bridge.yaml").write_text(
        "default_profile: test\n"
        "profiles:\n"
        "  test:\n"
        f"    source: {{format: generic, path: {json.dumps(str(source))}}}\n"
        "    targets:\n"
        f"      - {{format: hermes, path: {json.dumps(str(tmp_path / 'tgt'))}}}\n",
        encoding="utf-8",
    )

    assert cli._resolve_install_targets(None, False, named, ["global"]) == [
        AgentFormat.HERMES
    ]


def test_install_skips_a_config_whose_profile_is_missing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_detected_harnesses", lambda scopes: {})
    monkeypatch.setattr(cli, "_can_prompt", lambda: False)
    named = tmp_path / "elsewhere.yaml"
    named.write_text("default_profile: missing\nprofiles: {}\n", encoding="utf-8")
    (tmp_path / "skill-bridge.yaml").write_text(
        "default_profile: test\n"
        "profiles:\n"
        "  test:\n"
        "    source: {format: generic, path: /nowhere}\n"
        "    targets:\n"
        f"      - {{format: hermes, path: {json.dumps(str(tmp_path / 'tgt'))}}}\n",
        encoding="utf-8",
    )

    assert cli._resolve_install_targets(None, False, named, ["global"]) == [
        AgentFormat.HERMES
    ]


def test_an_auto_profile_says_where_its_skills_come_from():
    profile = SyncProfile(name="auto-import", auto_sources=True)

    assert cli._source_label(profile) == "auto (every other detected harness)"


def test_a_marker_naming_no_format_does_not_guess(tmp_path):
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\n---\n", encoding="utf-8")
    (skill / ".skill-bridge.json").write_text(
        json.dumps({"target-format": "not-a-format"}), encoding="utf-8"
    )

    assert cli._lint_target(skill, None) is None


def test_importing_the_package_entry_point_runs_nothing():
    """The guard keeps ``main`` out of the way when the file is only imported."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        runpy.run_module(
            "skill_bridge.__main__", run_name="skill_bridge.__main__", alter_sys=False
        )


def test_running_the_package_as_a_script_runs_the_group(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["skill-bridge"])

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit):
            runpy.run_module("skill_bridge", run_name="__main__", alter_sys=False)


def test_running_the_module_as_a_script_runs_the_group(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["skill-bridge"])

    # runpy warns that the module is already imported; the entry point is
    # what this checks, not that warning.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        with pytest.raises(SystemExit):
            runpy.run_module("skill_bridge.cli", run_name="__main__", alter_sys=False)
