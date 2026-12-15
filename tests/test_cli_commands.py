"""The command paths a normal run never reaches.

The other CLI tests walk the happy runs: a detected harness, a readable
config, a tree whose skills do not collide. Branch coverage showed that none
of the paths below ever ran, and each one is a message a user sees when
something is wrong — no harness installed, a config with no profile, a tree
two skills would land in the same folder. They are tested here so a change to
one of those messages is caught.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge import agent_paths, cache, cli
from skill_bridge.agent_paths import global_skill_root
from skill_bridge.cli import main
from skill_bridge.config import auto_import_config, save_config
from skill_bridge.converter import (
    DestinationClash,
    DuplicateDestinationsError,
    ExistingCopy,
    ExistingCopyError,
)
from skill_bridge.lint import LintIssue, LintReport
from skill_bridge.models import AgentFormat
from skill_bridge.prune import RemovalItem
from skill_bridge.sync import run_sync


def write_skill(root: Path, name: str, *, body: str = "# Demo\n") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} converted across harnesses in tests.\n"
        "---\n\n"
        f"{body}",
        encoding="utf-8",
    )
    return skill_dir


def write_config(
    tmp_path: Path,
    source: Path,
    target: Path,
    *,
    default_profile: str = "test",
    name: str = "skill-bridge.yaml",
) -> Path:
    config = {
        "default_profile": default_profile,
        "profiles": {
            "test": {
                "source": {"format": "generic", "path": str(source)},
                "targets": [{"format": "hermes", "path": str(target)}],
            }
        },
    }
    path = tmp_path / name
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(agent_paths, "user_home", lambda: fake_home)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return fake_home


def run(*args: str, input: str | None = None):
    return CliRunner().invoke(main, list(args), input=input)


def test_list_formats_names_every_exporter():
    result = run("list-formats")

    assert result.exit_code == 0, result.output
    assert "Supported Agent Formats" in result.output
    assert "hermes" in result.output
    assert "Global path" in result.output


def test_detect_says_when_no_harness_directory_exists(tmp_path, monkeypatch):
    empty = tmp_path / "empty-home"
    empty.mkdir()
    monkeypatch.setattr(agent_paths, "user_home", lambda: empty)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)

    result = run("detect")

    assert result.exit_code == 0, result.output
    assert "No harness skill directories found" in result.output
    assert "detected:" not in result.output


def test_detect_counts_a_shared_directory_once(home):
    # Codex and Amp both read ~/.agents/skills: one folder, two harnesses.
    shared = global_skill_root(AgentFormat.CODEX)
    shared.mkdir(parents=True, exist_ok=True)
    write_skill(shared, "demo")

    result = run("detect")

    assert result.exit_code == 0, result.output
    assert "2 harness(es) detected" in result.output
    assert "skill-bridge adopt --to amp" in result.output


def test_detect_with_one_harness_offers_no_cross_import(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "demo")

    result = run("detect")

    assert result.exit_code == 0, result.output
    assert "1 harness(es) detected: claude-code" in result.output
    assert "adopt --to" not in result.output


def test_init_writes_the_config_it_prints(home, tmp_path):
    out = tmp_path / "bridge" / "skill-bridge.yaml"

    result = run("init", "--output", str(out))

    assert result.exit_code == 0, result.output
    assert "Wrote" in result.output
    assert "Profile 'default'" in result.output
    assert "source: claude-code" in result.output
    assert "target: hermes" in result.output
    assert out.is_file()


def test_init_keeps_an_existing_config_unless_forced(home, tmp_path):
    out = tmp_path / "skill-bridge.yaml"
    out.write_text("profiles: {}\n", encoding="utf-8")

    refused = run("init", "--output", str(out))

    assert refused.exit_code == 1
    assert "Use --force to overwrite" in refused.output
    assert out.read_text(encoding="utf-8") == "profiles: {}\n"

    forced = run("init", "--output", str(out), "--force")

    assert forced.exit_code == 0, forced.output
    assert "Wrote" in forced.output


def test_install_with_one_override_path_for_both_scopes(home, tmp_path):
    out = tmp_path / "out"

    result = run(
        "install",
        "--harness",
        "hermes",
        "--scope",
        "both",
        "--to-path",
        str(out),
    )

    assert result.exit_code == 0, result.output
    # Both scopes resolve to the one override path: it is named once.
    assert result.output.count("Skills go to:") == 1
    assert "No skills found in any other harness" in result.output


def test_install_dry_run_writes_only_the_config(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "demo")

    result = run("install", "--harness", "hermes", "--dry-run")

    assert result.exit_code == 0, result.output
    assert "Dry run: would write" in result.output
    assert "Dry run: nothing written" in result.output
    assert not (global_skill_root(AgentFormat.HERMES) / "demo").exists()


def collision_tree(home) -> Path:
    """Two skills of one name in one harness tree: both want the same folder."""
    root = global_skill_root(AgentFormat.CLAUDE_CODE)
    write_skill(root / "one", "demo")
    write_skill(root / "two", "demo")
    return root


def test_install_refuses_two_skills_that_share_one_destination(home, monkeypatch):
    # Wide enough that the refusal is not folded mid-sentence.
    monkeypatch.setattr(cli.console, "width", 400)
    collision_tree(home)

    result = run("install", "--harness", "hermes")

    assert result.exit_code == 1
    assert "convert to the same folder" in result.output
    assert not (global_skill_root(AgentFormat.HERMES) / "demo").exists()


def test_install_dry_run_reports_the_collision_it_would_hit(home, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    collision_tree(home)

    result = run("install", "--harness", "hermes", "--dry-run")

    assert result.exit_code == 1
    assert "convert to the same folder" in result.output


def test_uninstall_to_path_needs_one_target(home):
    result = run("uninstall", "--all", "--to-path", str(Path.cwd()))

    assert result.exit_code == 2
    assert "--to-path" in result.output


def test_uninstall_all_without_a_harness_says_there_is_nothing_to_do(
    tmp_path, monkeypatch
):
    empty = tmp_path / "empty-home"
    empty.mkdir()
    monkeypatch.setattr(agent_paths, "user_home", lambda: empty)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)

    result = run("uninstall", "--all")

    assert result.exit_code == 0, result.output
    assert "Nothing to uninstall" in result.output


def test_uninstall_all_cleans_every_detected_harness(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "demo")

    result = run("uninstall", "--all")

    assert result.exit_code == 0, result.output
    assert "Harness: claude-code" in result.output
    assert "Nothing to remove" in result.output


def test_uninstall_checks_a_shared_override_path_once(home, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    out = tmp_path / "out"
    out.mkdir()

    result = run(
        "uninstall",
        "--harness",
        "hermes",
        "--scope",
        "both",
        "--to-path",
        str(out),
    )

    assert result.exit_code == 0, result.output
    # Both scopes resolve to the one override path: it is listed once.
    assert result.output.count(f"Skills in: {out}") == 1
    assert "Nothing to remove" in result.output


def test_uninstall_says_when_the_skill_directory_is_not_there(
    home, tmp_path, monkeypatch
):
    # Wide enough that a long temporary path is not folded mid-word.
    monkeypatch.setattr(cli.console, "width", 400)

    result = run(
        "uninstall", "--harness", "hermes", "--to-path", str(tmp_path / "nowhere")
    )

    assert result.exit_code == 0, result.output
    assert "(not found)" in result.output
    assert "Nothing to remove" not in result.output


def test_doctor_all_profiles_needs_a_profile(tmp_path):
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("profiles: {}\n", encoding="utf-8")

    result = run("doctor", "--all-profiles", "--config", str(config))

    assert result.exit_code == 1
    assert "no profiles to check" in result.output


def test_doctor_reports_a_missing_config_file(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No skill-bridge.yaml found. Run: skill-bridge init")

    monkeypatch.setattr(cli, "load_config", missing)

    result = run("doctor")

    assert result.exit_code == 1
    assert "No skill-bridge.yaml found" in result.output


def test_doctor_reports_a_profile_the_config_does_not_have(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt", default_profile="missing")

    result = run("doctor", "--config", str(config))

    assert result.exit_code == 1
    assert "Profile 'missing' not found" in result.output


def test_doctor_fix_over_all_profiles_skips_a_clean_one(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    # Nothing was ever installed into this target, so the profile is clean.
    config = write_config(tmp_path, source, tmp_path / "tgt")

    result = run("doctor", "--all-profiles", "--fix", "--config", str(config))

    assert result.exit_code == 0, result.output
    assert "nothing to fix" in result.output
    assert "All profiles:" not in result.output


def test_adopt_dry_run_reports_a_collision(home, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    collision_tree(home)

    result = run("adopt", "--to", "hermes", "--dry-run")

    assert result.exit_code == 1
    assert "convert to the same folder" in result.output


def test_accept_reports_an_unknown_profile(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt", default_profile="missing")

    result = run("accept", "--config", str(config))

    assert result.exit_code == 1
    assert "Profile 'missing' not found" in result.output


def test_accept_reports_a_missing_config_file(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No skill-bridge.yaml found. Run: skill-bridge init")

    monkeypatch.setattr(cli, "load_config", missing)

    result = run("accept")

    assert result.exit_code == 1
    assert "No skill-bridge.yaml found" in result.output


def test_annotate_reports_an_unknown_profile(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt", default_profile="missing")

    result = run("annotate", "--config", str(config))

    assert result.exit_code == 1
    assert "Profile 'missing' not found" in result.output


def test_annotate_reports_a_missing_config_file(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No skill-bridge.yaml found. Run: skill-bridge init")

    monkeypatch.setattr(cli, "load_config", missing)

    result = run("annotate")

    assert result.exit_code == 1
    assert "No skill-bridge.yaml found" in result.output


def test_diff_reports_a_missing_config_file(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No skill-bridge.yaml found. Run: skill-bridge init")

    monkeypatch.setattr(cli, "load_config", missing)

    result = run("diff")

    assert result.exit_code == 1
    assert "No skill-bridge.yaml found" in result.output


def test_diff_names_a_copy_it_could_not_compare(tmp_path, home, monkeypatch):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    run_sync(config_path=config)

    # The conversion `doctor` and `diff` share is what fails; the copy itself
    # reads fine, so the problem has to be named rather than called clean.
    def unreadable(source_path, target_format, source_hash):
        return None, "could not re-convert the source (boom)"

    monkeypatch.setattr(cache, "expected_files", unreadable)

    result = run("diff", "--config", str(config))

    assert result.exit_code == 0, result.output
    assert "could not re-convert the source (boom)" in result.output


def test_inspect_prints_what_a_skill_directory_holds(tmp_path, home):
    skill = write_skill(tmp_path / "skills", "demo")
    (skill / "references").mkdir()

    result = run("inspect", str(skill))

    assert result.exit_code == 0, result.output
    assert "Name:" in result.output
    assert "demo" in result.output
    assert "references" in result.output
    assert "Frontmatter keys:" in result.output


def test_validate_needs_a_path(home):
    result = run("validate")

    assert result.exit_code == 2
    assert "Missing argument 'SOURCE'" in result.output


def test_lint_needs_a_path(home):
    result = run("lint")

    assert result.exit_code == 2
    assert "Missing argument 'PATH'" in result.output


def test_lint_drops_matrix_when_json_is_asked_for(home, tmp_path):
    skill = write_skill(tmp_path / "skills", "demo")

    result = run("lint", str(skill), "--json", "--matrix")

    assert result.exit_code == 2
    assert "--json reports a tree" in result.output


def test_lint_matrix_names_each_conversion_that_failed(tmp_path, home, monkeypatch):
    skill = write_skill(tmp_path / "skills", "demo")
    # A conversion that fails is the one report the CLI has to print line by
    # line; a real one needs a source no exporter can read.
    reports = {
        fmt: LintReport(
            skill_dir=tmp_path,
            target_format=fmt,
            issues=[LintIssue("error", "convert", "could not convert (boom)")],
        )
        for fmt in AgentFormat
    }
    monkeypatch.setattr(cli, "lint_matrix", lambda path: reports)

    result = run("lint", "--matrix", str(skill))

    assert result.exit_code == 1
    assert "could not convert (boom)" in result.output
    assert "17 format(s) checked, 17 failed." in result.output


def test_convert_says_when_a_tree_holds_no_skill(tmp_path, home):
    empty = tmp_path / "empty"
    empty.mkdir()

    result = run("convert", str(empty), "--to", "hermes")

    assert result.exit_code == 1
    assert "No SKILL.md files found" in result.output


def test_convert_reports_a_copy_it_may_not_replace(tmp_path, home, monkeypatch):
    monkeypatch.setattr(cli.console, "width", 400)
    skill = write_skill(tmp_path / "src", "demo")
    existing = ExistingCopy(
        path=tmp_path / "out" / "demo", generated=False, edited=False
    )

    def refuse(*args, **kwargs):
        raise ExistingCopyError(existing)

    monkeypatch.setattr(cli, "convert_skill", refuse)

    result = run(
        "convert", str(skill), "--to", "hermes", "--output", str(tmp_path / "out")
    )

    assert result.exit_code == 1
    assert str(existing.path) in result.output


def test_reverse_names_a_skill_it_cannot_find(tmp_path, home):
    src = tmp_path / "hermes"
    write_skill(src, "demo")

    result = run(
        "reverse",
        "--from",
        "hermes",
        "--to",
        "claude-code",
        "--from-path",
        str(src),
        "--to-path",
        str(tmp_path / "claude"),
        "--skill",
        "nope",
    )

    assert result.exit_code == 1
    assert "Skill not found" in result.output


def test_reverse_converts_only_the_skill_it_named(tmp_path, home):
    src = tmp_path / "hermes"
    write_skill(src, "demo")
    write_skill(src, "other")

    result = run(
        "reverse",
        "--from",
        "hermes",
        "--to",
        "claude-code",
        "--from-path",
        str(src),
        "--to-path",
        str(tmp_path / "claude"),
        "--skill",
        "demo",
    )

    assert result.exit_code == 0, result.output
    assert "Reverse sync complete:" in result.output
    assert (tmp_path / "claude" / "demo" / "SKILL.md").is_file()
    assert not (tmp_path / "claude" / "other").exists()


def test_sync_all_profiles_reports_a_missing_config_file(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No skill-bridge.yaml found. Run: skill-bridge init")

    monkeypatch.setattr(cli, "load_config", missing)

    result = run("sync", "--all-profiles")

    assert result.exit_code == 1
    assert "No skill-bridge.yaml found" in result.output


def test_sync_all_profiles_needs_a_profile(tmp_path):
    config = tmp_path / "skill-bridge.yaml"
    config.write_text("profiles: {}\n", encoding="utf-8")

    result = run("sync", "--all-profiles", "--config", str(config))

    assert result.exit_code == 1
    assert "No profiles in the config to sync" in result.output


def test_sync_names_an_unknown_profile(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt", default_profile="missing")

    result = run("sync", "--config", str(config))

    assert result.exit_code == 1
    assert "Profile 'missing' not found" in result.output


def test_sync_labels_an_auto_import_profile(tmp_path, home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "demo")
    config = tmp_path / "skill-bridge.yaml"
    save_config(auto_import_config([AgentFormat.HERMES]), config)

    result = run("sync", "--config", str(config))

    assert result.exit_code == 0, result.output
    assert "sources: auto (every other detected harness)" in result.output
    assert (global_skill_root(AgentFormat.HERMES) / "demo" / "SKILL.md").is_file()


def test_sync_reports_two_skills_that_share_one_destination(
    tmp_path, home, monkeypatch
):
    # Wide enough that the refusal is one line, as it is on a real terminal.
    monkeypatch.setattr(cli.console, "width", 400)
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    clash = DestinationClash(
        path=target / "demo", skills=[source / "demo", source / "other"]
    )

    def refuse(**kwargs):
        raise DuplicateDestinationsError([clash])

    monkeypatch.setattr(cli, "run_sync", refuse)

    result = run("sync", "--config", str(config))

    assert result.exit_code == 1
    assert "both convert to the same" in result.output


def test_sync_prune_names_an_unknown_profile(tmp_path, home, monkeypatch):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt")
    monkeypatch.setattr(cli, "run_sync", lambda **kwargs: [])

    def missing(**kwargs):
        raise KeyError("Profile 'nope' not found. Available: test")

    monkeypatch.setattr(cli, "run_prune", missing)

    result = run("sync", "--config", str(config), "--prune")

    assert result.exit_code == 1
    assert "Profile 'nope' not found" in result.output


def test_sync_prune_reports_a_missing_config_file(tmp_path, home, monkeypatch):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt")
    monkeypatch.setattr(cli, "run_sync", lambda **kwargs: [])

    def missing(**kwargs):
        raise FileNotFoundError("No skill-bridge.yaml found. Run: skill-bridge init")

    monkeypatch.setattr(cli, "run_prune", missing)

    result = run("sync", "--config", str(config), "--prune")

    assert result.exit_code == 1
    assert "No skill-bridge.yaml found" in result.output


def test_fetch_names_an_unknown_profile(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt", default_profile="missing")

    result = run("fetch", "--config", str(config))

    assert result.exit_code == 1
    assert "Profile 'missing' not found" in result.output


def test_fetch_reports_a_missing_config_file(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No skill-bridge.yaml found. Run: skill-bridge init")

    monkeypatch.setattr(cli, "load_config", missing)

    result = run("fetch")

    assert result.exit_code == 1
    assert "No skill-bridge.yaml found" in result.output


def test_watch_reports_a_missing_config_file(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError("No skill-bridge.yaml found. Run: skill-bridge init")

    monkeypatch.setattr(cli, "load_config", missing)

    result = run("watch")

    assert result.exit_code == 1
    assert "No skill-bridge.yaml found" in result.output


def test_watch_says_it_is_waiting_and_calls_the_callbacks_it_was_given(
    tmp_path, home, monkeypatch
):
    # A source directory that does not exist has no root to watch.
    config = write_config(tmp_path, tmp_path / "src", tmp_path / "tgt")
    gone = RemovalItem(
        skill_dir=tmp_path / "tgt" / "gone",
        target_format=AgentFormat.HERMES,
        target_root=tmp_path / "tgt",
        source_path=None,
        reason="source gone",
    )

    def fake(profile_name=None, **kwargs):
        kwargs["on_error"](RuntimeError("a sync failed"))
        kwargs["on_prune"]([])
        kwargs["on_prune"]([gone])

    monkeypatch.setattr(cli, "watch_from_config", fake)

    result = run("watch", "--config", str(config), "--merge")

    assert result.exit_code == 0, result.output
    assert "none found yet, waiting for one to appear" in result.output
    assert "Edits: merged across harnesses" in result.output
    assert "Sync failed" in result.output
    assert "Removed gone (hermes)" in result.output


def test_watch_reports_a_watcher_that_cannot_start(tmp_path, home, monkeypatch):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt")

    def refuse(profile_name=None, **kwargs):
        raise RuntimeError("watch needs the watchdog package")

    monkeypatch.setattr(cli, "watch_from_config", refuse)

    result = run("watch", "--config", str(config))

    assert result.exit_code == 1
    assert "watchdog" in result.output


def test_sync_json_reports_conversions_without_other_lines(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt")

    result = run("sync", "--config", str(config), "--json")

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["report-version"] == 1
    assert doc["profile"] == "test"
    assert doc["dry-run"] is False
    assert doc["prune"] is None
    assert doc["refresh-failures"] == []
    assert doc["summary"] == {
        "conversions": 1,
        "skipped": 0,
        "refresh-failures": 0,
        "pruned": 0,
    }
    (conversion,) = doc["conversions"]
    assert conversion["skill"] == "demo"
    assert conversion["target"] == "hermes"
    assert conversion["action"] == "synced"
    assert conversion["output"] == str(tmp_path / "tgt" / "demo")
    assert conversion["replaced"] is None
    # The warnings a human run prints travel in the document too.
    assert any("When to Use" in warning for warning in conversion["warnings"])


def test_sync_json_dry_run_reports_would_write_and_writes_nothing(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt")

    result = run("sync", "--config", str(config), "--dry-run", "--json")

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["dry-run"] is True
    assert doc["conversions"][0]["action"] == "would-write"
    assert not (tmp_path / "tgt" / "demo").exists()


def test_sync_json_prune_reports_planned_and_removed_copies(tmp_path, home):
    source = tmp_path / "src"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, tmp_path / "tgt")
    run("sync", "--config", str(config))
    (source / "demo" / "SKILL.md").unlink()
    (source / "demo").rmdir()

    dry = run("sync", "--config", str(config), "--prune", "--dry-run", "--json")

    assert dry.exit_code == 0, dry.output
    doc = json.loads(dry.output)
    assert doc["prune"]["dry-run"] is True
    assert [item["skill"] for item in doc["prune"]["planned"]] == ["demo"]
    assert doc["prune"]["removed"] == []
    assert doc["summary"]["pruned"] == 0
    assert doc["warnings"]
    assert (tmp_path / "tgt" / "demo" / "SKILL.md").is_file()

    real = run("sync", "--config", str(config), "--prune", "--json")

    assert real.exit_code == 0, real.output
    doc = json.loads(real.output)
    assert [item["skill"] for item in doc["prune"]["removed"]] == ["demo"]
    assert doc["prune"]["removed"][0]["target"] == "hermes"
    assert doc["summary"]["pruned"] == 1
    assert not (tmp_path / "tgt" / "demo").exists()


def test_sync_json_all_profiles_is_one_document(tmp_path, home):
    one = tmp_path / "one"
    two = tmp_path / "two"
    write_skill(one, "from-one")
    write_skill(two, "from-two")
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "one",
                "profiles": {
                    "one": {
                        "sources": [{"format": "generic", "path": str(one)}],
                        "targets": [{"format": "hermes", "path": str(tmp_path / "t1")}],
                    },
                    "two": {
                        "sources": [{"format": "generic", "path": str(two)}],
                        "targets": [{"format": "hermes", "path": str(tmp_path / "t2")}],
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    result = run("sync", "--config", str(config), "--all-profiles", "--json")

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert doc["report-version"] == 1
    assert [item["profile"] for item in doc["profiles"]] == ["one", "two"]
    assert [item["conversions"][0]["skill"] for item in doc["profiles"]] == [
        "from-one",
        "from-two",
    ]
    assert "Profile:" not in result.output


def test_sync_json_prints_no_document_when_the_run_fails(tmp_path, home):
    config = write_config(tmp_path, tmp_path / "missing", tmp_path / "tgt")

    result = run("sync", "--config", str(config), "--json")

    assert result.exit_code == 1
    assert not result.output.lstrip().startswith("{")
    assert "Traceback" not in result.output


def test_batch_all_agents_plans_every_format(tmp_path, home):
    write_skill(tmp_path / "skills", "demo")

    result = run("batch", str(tmp_path / "skills"), "--all-agents", "--dry-run")

    assert result.exit_code == 0, result.output
    assert "Would write" in result.output
    assert "17 skill(s)" in result.output


def test_batch_needs_a_target_format(tmp_path, home):
    result = run("batch", str(tmp_path))

    assert result.exit_code == 1
    assert "Specify --all-agents" in result.output


def test_sync_prune_does_not_hide_a_misspelled_skill_name(tmp_path, home):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    assert run("sync", "--config", str(config)).exit_code == 0

    typo = run("sync", "--config", str(config), "--skill", "no-such-skill", "--prune")

    assert typo.exit_code == 1
    assert "Skill 'no-such-skill' not found" in typo.output
    assert (target / "demo" / "SKILL.md").is_file()


def test_sync_prune_still_removes_a_named_skill_that_disappeared(tmp_path, home):
    source, target = tmp_path / "src", tmp_path / "tgt"
    write_skill(source, "demo")
    write_skill(source, "kept")
    config = write_config(tmp_path, source, target)
    assert run("sync", "--config", str(config)).exit_code == 0
    (source / "demo").rename(tmp_path / "demo-gone")

    result = run("sync", "--config", str(config), "--skill", "demo", "--prune")

    assert result.exit_code == 0, result.output
    assert not (target / "demo").exists()
    assert (target / "kept" / "SKILL.md").is_file()


def test_sync_prune_fails_on_a_named_skill_when_auto_finds_no_source(tmp_path, home):
    target = tmp_path / "tgt"
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "test",
                "profiles": {
                    "test": {
                        "sources": "auto",
                        "targets": [{"format": "hermes", "path": str(target)}],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    named = run("sync", "--config", str(config), "--skill", "demo", "--prune")
    assert named.exit_code == 1
    assert "No source harness found" in " ".join(named.output.split())

    # Without a name, a prune run still succeeds when there is nothing to import.
    plain = run("sync", "--config", str(config), "--prune")
    assert plain.exit_code == 0


def test_inspect_reports_a_skill_it_cannot_read(tmp_path):
    skill = write_skill(tmp_path / "src", "demo")
    (skill / "SKILL.md").write_text(
        "---\ndescription: [unclosed\n---\n", encoding="utf-8"
    )

    result = run("inspect", str(skill))

    assert result.exit_code == 1
    assert "not valid YAML" in " ".join(result.output.split())


def test_validate_reports_an_unreadable_skill_as_a_finding(tmp_path):
    skill = write_skill(tmp_path / "src", "demo")
    (skill / "SKILL.md").write_text(
        "---\ndescription: [unclosed\n---\n", encoding="utf-8"
    )

    result = run("validate", str(skill), "--json")

    assert result.exit_code == 1
    document = json.loads(result.output)
    assert document["failed"] == 1
    assert document["findings"][0]["rule"] == "parse"
    assert "not valid YAML" in document["findings"][0]["message"]


def test_convert_reports_an_unreadable_skill_without_a_traceback(tmp_path):
    skill = write_skill(tmp_path / "src", "demo")
    (skill / "SKILL.md").write_text(
        "---\ndescription: [unclosed\n---\n", encoding="utf-8"
    )

    result = run("convert", str(skill), "--to", "hermes", "-o", str(tmp_path / "out"))

    assert result.exit_code == 1
    assert "not valid YAML" in " ".join(result.output.split())
    assert not (tmp_path / "out" / "demo").exists()


def test_sync_reports_an_unreadable_source_without_a_traceback(tmp_path):
    source, target = tmp_path / "src", tmp_path / "tgt"
    skill = write_skill(source, "demo")
    config = write_config(tmp_path, source, target)
    (skill / "SKILL.md").write_text(
        "---\ndescription: [unclosed\n---\n", encoding="utf-8"
    )

    result = run("sync", "--config", str(config))

    # One unreadable skill is reported and skipped; the run itself succeeds,
    # as it does for a copy a merge left conflicted. `doctor --strict` is the
    # gate that fails on it.
    assert result.exit_code == 0, result.output
    assert "not valid YAML" in " ".join(result.output.split())
    assert "was not synced" in " ".join(result.output.split())
    assert not (target / "demo").exists()
