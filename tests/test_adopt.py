"""Automatic cross-harness import: any harness -> your harness."""

import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from skill_bridge import agent_paths, cli
from skill_bridge.adopt import plan_adopt, run_adopt, source_roots
from skill_bridge.agent_paths import global_skill_root
from skill_bridge.cli import main
from skill_bridge.config import (
    BridgeConfig,
    SkillLocation,
    SyncProfile,
    auto_import_config,
    load_config,
    save_config,
)
from skill_bridge.models import AgentFormat
from skill_bridge.provenance import is_bridge_generated, read_marker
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


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(agent_paths, "user_home", lambda: fake_home)
    return fake_home


def test_imports_from_every_other_harness(home):
    expected = {
        AgentFormat.CLAUDE_CODE: "claude-helper",
        AgentFormat.CURSOR: "cursor-helper",
        AgentFormat.GEMINI: "gemini-helper",
        AgentFormat.COPILOT: "copilot-helper",
        AgentFormat.OPENCODE: "opencode-helper",
        AgentFormat.CODEX: "codex-helper",
    }
    for fmt, name in expected.items():
        write_skill(global_skill_root(fmt), name)

    report = run_adopt(AgentFormat.HERMES)

    assert report.target_root == global_skill_root(AgentFormat.HERMES)
    imported = {item.skill_name for item in report.items if item.action == "import"}
    assert imported == set(expected.values())

    for name in expected.values():
        dest = report.target_root / name
        assert (dest / "SKILL.md").is_file()
        assert is_bridge_generated(dest)
        assert read_marker(dest)["target-format"] == "hermes"


def test_shared_agents_folder_is_not_copied_into_itself(home):
    write_skill(global_skill_root(AgentFormat.CODEX), "shared-skill")

    report = plan_adopt(AgentFormat.AMP)  # both use ~/.agents/skills

    assert report.items == []
    target_real = os.path.realpath(global_skill_root(AgentFormat.AMP))
    assert all(
        os.path.realpath(root) != target_real
        for _, root in source_roots(AgentFormat.AMP)
    )


def test_duplicate_names_are_imported_once(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "same-skill")
    write_skill(global_skill_root(AgentFormat.CURSOR), "same-skill")

    report = run_adopt(AgentFormat.HERMES)

    assert report.count("import") == 1
    assert report.count("skip") == 1


def test_adopt_refuses_two_skills_of_one_name_in_one_tree(home):
    root = global_skill_root(AgentFormat.CLAUDE_CODE)
    for folder in ("a", "b"):
        skill = root / folder
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: same-skill\ndescription: One of two copies.\n---\n\n"
            f"# From {folder}\n",
            encoding="utf-8",
        )

    result = CliRunner().invoke(main, ["adopt", "--to", "hermes"])

    assert result.exit_code == 1, result.output
    assert "bothconverttothesamefolder" in "".join(result.output.split())
    # One of the two is not imported: the tree is refused as a whole.
    assert not (global_skill_root(AgentFormat.HERMES) / "same-skill").exists()


def test_adopt_reports_an_unreadable_source_and_exits_1(home):
    skill = write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "broken")
    (skill / "SKILL.md").write_text(
        "---\ndescription: [unclosed\n---\n", encoding="utf-8"
    )

    result = CliRunner().invoke(main, ["adopt", "--to", "hermes"])

    assert result.exit_code == 1, result.output
    assert "error=1" in " ".join(result.output.split())
    assert not (global_skill_root(AgentFormat.HERMES) / "broken").exists()


def test_cli_adopt_keeps_brackets_in_a_source_path(tmp_path, monkeypatch):
    """A skip reason quotes the harness path it already imported from."""
    home = tmp_path / "home [old]"
    home.mkdir()
    monkeypatch.setattr(agent_paths, "user_home", lambda: home)
    # Wide enough that a long path is not folded mid-token by the reporter.
    monkeypatch.setattr(cli.console, "width", 400)
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "demo")
    write_skill(global_skill_root(AgentFormat.CURSOR), "demo")

    result = CliRunner().invoke(main, ["adopt", "--to", "hermes"])

    assert result.exit_code == 0, result.output
    reason = next(
        line for line in result.output.splitlines() if "already importing" in line
    )
    assert "home [old]" in reason, result.output


def test_native_skill_is_protected_unless_forced(home):
    write_skill(
        global_skill_root(AgentFormat.CLAUDE_CODE), "protected", body="# Upstream\n"
    )
    native = write_skill(
        global_skill_root(AgentFormat.HERMES), "protected", body="# Mine\n"
    )

    report = run_adopt(AgentFormat.HERMES)
    assert report.count("skip") == 1
    assert "# Mine" in (native / "SKILL.md").read_text(encoding="utf-8")

    forced = run_adopt(AgentFormat.HERMES, force=True)
    assert forced.count("overwrite") == 1
    assert "# Upstream" in (native / "SKILL.md").read_text(encoding="utf-8")


def test_repeat_runs_update_instead_of_duplicating(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "refresh-me")

    first = run_adopt(AgentFormat.HERMES)
    assert first.count("import") == 1

    second = run_adopt(AgentFormat.HERMES)
    assert second.count("import") == 0
    assert second.count("update") == 1
    assert len(list(first.target_root.iterdir())) == 1


def test_dry_run_writes_nothing(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "preview-me")

    report = run_adopt(AgentFormat.HERMES, dry_run=True)

    assert report.count("import") == 1
    assert not (report.target_root / "preview-me").exists()


def test_from_filter_limits_sources(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "claude-only")
    write_skill(global_skill_root(AgentFormat.GEMINI), "gemini-only")

    report = run_adopt(AgentFormat.OPENCODE, from_formats=[AgentFormat.GEMINI])

    assert report.skill_names(written_only=True) == ["gemini-only"]


def test_auto_import_config_round_trip_and_sync(home, tmp_path):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "alpha")
    write_skill(global_skill_root(AgentFormat.CURSOR), "beta")

    cfg = auto_import_config(AgentFormat.OPENCODE)
    path = save_config(cfg, tmp_path / "skill-bridge.yaml")
    loaded = load_config(path)

    profile = loaded.get_profile(None)
    assert profile.auto_sources is True
    assert profile.targets[0].format is AgentFormat.OPENCODE

    results = run_sync(config_path=path)
    assert {r.skill_name for r in results} == {"alpha", "beta"}
    target = global_skill_root(AgentFormat.OPENCODE)
    assert (target / "alpha" / "SKILL.md").is_file()
    assert (target / "beta" / "SKILL.md").is_file()


def test_project_scope_auto_import_config_targets_project(tmp_path, monkeypatch, home):
    """`install --scope project` must write a profile that syncs where it wrote."""
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    write_skill(project / ".cursor" / "skills", "project-skill")

    cfg = auto_import_config(AgentFormat.HERMES, scope="project")
    profile = cfg.get_profile(None)
    assert profile.source_scope == "project"
    assert profile.targets[0].path == project / ".hermes" / "skills"

    path = save_config(cfg, project / "skill-bridge.yaml")
    loaded = load_config(path).get_profile(None)
    assert loaded.targets[0].path == project / ".hermes" / "skills"
    assert loaded.source_scope == "project"

    results = run_sync(config_path=path)
    assert {r.skill_name for r in results} == {"project-skill"}
    assert (project / ".hermes" / "skills" / "project-skill" / "SKILL.md").is_file()
    assert not global_skill_root(AgentFormat.HERMES).exists()


def test_project_scope_auto_import_config_uses_project_sources(
    tmp_path, monkeypatch, home
):
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    write_skill(project / ".gemini" / "skills", "only-in-project")

    profile = auto_import_config(
        AgentFormat.HERMES, from_formats=[AgentFormat.GEMINI], scope="project"
    ).get_profile(None)

    assert profile.sources[0].path == project / ".gemini" / "skills"


def test_reinstall_with_new_scope_moves_the_auto_import_profile(
    tmp_path, monkeypatch, home
):
    """A re-run with another scope must move the profile, not keep both targets."""
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "global-skill")
    write_skill(project / ".cursor" / "skills", "project-skill")
    cfg_path = project / "skill-bridge.yaml"

    first = CliRunner().invoke(main, ["install", "--harness", "hermes", "--no-sync"])
    assert first.exit_code == 0, first.output
    assert load_config(cfg_path).get_profile(None).targets[0].path == global_skill_root(
        AgentFormat.HERMES
    )

    second = CliRunner().invoke(
        main, ["install", "--harness", "hermes", "--scope", "project", "--no-sync"]
    )
    assert second.exit_code == 0, second.output
    assert "Updated" in " ".join(second.output.split())

    profile = load_config(cfg_path).get_profile(None)
    assert profile.source_scope == "project"
    assert [t.path for t in profile.targets] == [project / ".hermes" / "skills"]

    run_sync(config_path=cfg_path)
    assert (project / ".hermes" / "skills" / "project-skill" / "SKILL.md").is_file()


def test_reinstall_warns_when_config_has_no_auto_import_profile(
    tmp_path, monkeypatch, home
):
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    write_skill(project / ".cursor" / "skills", "project-skill")
    cfg_path = project / "skill-bridge.yaml"
    hand_written = BridgeConfig(
        profiles={
            "mine": SyncProfile(
                name="mine",
                auto_sources=True,
                targets=[
                    SkillLocation(
                        format=AgentFormat.HERMES,
                        path=project / ".hermes" / "skills",
                        scope="project",
                    )
                ],
            )
        },
        default_profile="mine",
    )
    save_config(hand_written, cfg_path)

    result = CliRunner().invoke(
        main, ["install", "--harness", "hermes", "--scope", "project", "--no-sync"]
    )

    assert result.exit_code == 0, result.output
    output = " ".join(result.output.split())
    assert "no readable 'auto-import' profile" in output
    assert "--force" in output
    loaded = load_config(cfg_path)
    assert loaded.default_profile == "mine"
    assert list(loaded.profiles) == ["mine"]

    forced = CliRunner().invoke(
        main,
        [
            "install",
            "--harness",
            "hermes",
            "--scope",
            "project",
            "--force",
            "--no-sync",
        ],
    )
    assert forced.exit_code == 0, forced.output
    assert list(load_config(cfg_path).profiles) == ["auto-import"]


def test_project_scope_import(tmp_path, monkeypatch, home):
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    write_skill(project / ".cursor" / "skills", "project-skill")

    report = run_adopt(AgentFormat.CLAUDE_CODE, scope="project")

    assert report.target_root == project / ".claude" / "skills"
    assert (report.target_root / "project-skill" / "SKILL.md").is_file()


@pytest.mark.parametrize(
    "fmt,suffix",
    [
        (AgentFormat.CLAUDE_CODE, ".claude/skills"),
        (AgentFormat.HERMES, ".hermes/skills"),
        (AgentFormat.CODEX, ".agents/skills"),
        (AgentFormat.CURSOR, ".cursor/skills"),
        (AgentFormat.WINDSURF, ".codeium/windsurf/skills"),
        (AgentFormat.DEVIN, ".config/devin/skills"),
        (AgentFormat.CLINE, ".cline/skills"),
        (AgentFormat.OPENCODE, ".config/opencode/skills"),
        (AgentFormat.GEMINI, ".gemini/skills"),
        (AgentFormat.COPILOT, ".copilot/skills"),
        (AgentFormat.GOOSE, ".config/goose/skills"),
        (AgentFormat.OPENHANDS, ".openhands/skills"),
        (AgentFormat.ROO, ".roo/skills"),
        (AgentFormat.CONTINUE, ".continue/skills"),
        (AgentFormat.AMP, ".agents/skills"),
    ],
)
def test_global_install_paths(fmt, suffix):
    assert str(global_skill_root(fmt)).replace("\\", "/").endswith(suffix)


@pytest.mark.parametrize(
    "alias,expected",
    [
        ("gemini-cli", AgentFormat.GEMINI),
        ("github-copilot", AgentFormat.COPILOT),
        ("open-code", AgentFormat.OPENCODE),
        ("goose-cli", AgentFormat.GOOSE),
        ("zed", AgentFormat.AMP),
        ("continue-dev", AgentFormat.CONTINUE),
        ("devin-desktop", AgentFormat.DEVIN),
    ],
)
def test_harness_aliases(alias, expected):
    assert AgentFormat.from_string(alias) is expected


HARNESSES = [fmt for fmt in AgentFormat if fmt is not AgentFormat.GENERIC]


@pytest.mark.parametrize("target", HARNESSES, ids=lambda f: f.value)
def test_install_into_every_harness(target, home):
    """Installing into any harness pulls in every other harness's skills."""
    target_real = os.path.realpath(global_skill_root(target))
    by_root: dict[str, AgentFormat] = {}
    for fmt in HARNESSES:
        real = os.path.realpath(global_skill_root(fmt))
        if real == target_real or real in by_root:
            continue
        by_root[real] = fmt
        write_skill(global_skill_root(fmt), f"from-{fmt.value}")

    report = run_adopt(target)

    expected = {f"from-{fmt.value}" for fmt in by_root.values()}
    assert {
        item.skill_name for item in report.items if item.action == "import"
    } == expected
    for name in expected:
        dest = report.target_root / name
        assert (dest / "SKILL.md").is_file()
        assert read_marker(dest)["target-format"] == target.value
        assert read_marker(dest)["source-format"] != target.value
