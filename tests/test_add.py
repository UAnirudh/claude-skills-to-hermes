"""`skill-bridge add <url>`: connect a git skills repository in one command.

The tests build real git repositories in temporary directories, so they need
no network. A fake home keeps every target copy out of the developer's own
harness directories.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge import agent_paths
from skill_bridge.add import AddError, discover_repository
from skill_bridge.agent_paths import global_skill_root
from skill_bridge.cli import main
from skill_bridge.config import load_config
from skill_bridge.models import AgentFormat

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def write_skill(
    root: Path,
    relative: str,
    *,
    name: str | None = None,
    body: str = "Read the diff.",
    extra: str = "",
) -> Path:
    path = root / relative
    path.mkdir(parents=True, exist_ok=True)
    skill_name = name or path.name
    (path / "SKILL.md").write_text(
        "---\n"
        f"name: {skill_name}\n"
        f"description: {skill_name} test skill.\n"
        f"{extra}"
        "---\n\n"
        f"# {skill_name}\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def init_repo(repo: Path) -> None:
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add skills")


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def make_repo(
    root: Path,
    *,
    relative: str = "skills/code-review",
    name: str = "code-review",
    body: str = "Read the diff.",
    extra: str = "",
) -> Path:
    repo = root / "skills-repo"
    write_skill(repo, relative, name=name, body=body, extra=extra)
    init_repo(repo)
    return repo


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    home.mkdir()
    project = (tmp_path / "project").resolve()
    project.mkdir()
    monkeypatch.setattr(agent_paths, "user_home", lambda: home)
    monkeypatch.chdir(project)
    return {"home": home, "project": project, "root": tmp_path}


def run(*args: str):
    return CliRunner().invoke(main, list(args))


def flat(text: str) -> str:
    return " ".join(text.split())


def test_add_fetches_discovers_writes_profile_and_syncs(tmp_path, workspace):
    repo = make_repo(tmp_path)

    result = run("add", str(repo), "--target", "hermes")

    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "Found 1 skill(s) in skills: code-review" in text
    assert "Synced 1 conversion(s)" in text
    assert "Keep it current: skill-bridge sync --profile skills-repo" in text
    assert (
        "Follow it live: skill-bridge watch --profile skills-repo --fetch-interval 60"
        in text
    )

    cfg_path = workspace["project"] / "skill-bridge.yaml"
    assert cfg_path.is_file()
    cfg = load_config(cfg_path)
    assert cfg.default_profile == "skills-repo"
    profile = cfg.profiles["skills-repo"]
    assert len(profile.sources) == 1
    source = profile.sources[0]
    assert source.git is not None
    assert source.format is AgentFormat.OPENAGENTS
    assert source.git.url == str(repo)
    assert source.git.subdir == "skills"
    assert [target.format for target in profile.targets] == [AgentFormat.HERMES]
    assert (
        profile.targets[0].path == (workspace["home"] / ".hermes" / "skills").resolve()
    )
    built = workspace["home"] / ".hermes" / "skills" / "code-review" / "SKILL.md"
    assert built.is_file()
    assert "Read the diff." in built.read_text(encoding="utf-8")


def test_add_reads_the_harness_layout_and_format(tmp_path, workspace):
    repo = make_repo(tmp_path, relative=".claude/skills/code-review")

    result = run("add", str(repo), "--target", "hermes")

    assert result.exit_code == 0, result.output
    profile = load_config(workspace["project"] / "skill-bridge.yaml").profiles[
        "skills-repo"
    ]
    source = profile.sources[0]
    assert source.format is AgentFormat.CLAUDE_CODE
    assert source.git is not None
    assert source.git.subdir == ".claude/skills"
    assert (
        workspace["home"] / ".hermes" / "skills" / "code-review" / "SKILL.md"
    ).is_file()


def test_add_uses_an_explicit_ref_path_format_and_profile(tmp_path, workspace):
    repo = make_repo(tmp_path, relative="pack/group/code-review")
    git(repo, "checkout", "-q", "-b", "next")
    write_skill(repo, "pack/group/release", name="release", body="Ship it.")
    commit_all(repo, "add release")

    result = run(
        "add",
        str(repo),
        "--ref",
        "next",
        "--path",
        "pack/group",
        "--format",
        "claude-code",
        "--profile",
        "team",
        "--target",
        "hermes",
    )

    assert result.exit_code == 0, result.output
    assert "Found 2 skill(s)" in flat(result.output)
    cfg = load_config(workspace["project"] / "skill-bridge.yaml")
    assert cfg.default_profile == "team"
    profile = cfg.profiles["team"]
    source = profile.sources[0]
    assert source.format is AgentFormat.CLAUDE_CODE
    assert source.git is not None
    assert (source.git.ref, source.git.subdir) == ("next", "pack/group")
    target = workspace["home"] / ".hermes" / "skills" / "release" / "SKILL.md"
    assert target.is_file()
    assert "Ship it." in target.read_text(encoding="utf-8")


def test_add_dry_run_reports_the_plan_without_writing_config_or_skill(
    tmp_path, workspace
):
    repo = make_repo(tmp_path)

    result = run("add", str(repo), "--target", "hermes", "--dry-run")

    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "Dry run: would write" in text
    assert "would code-review -> hermes" in text
    assert "Would sync 1 conversion(s)" in text
    assert "Re-run without --dry-run to add it." in text
    assert not (workspace["project"] / "skill-bridge.yaml").exists()
    assert not (workspace["home"] / ".hermes" / "skills").exists()


def test_add_dry_run_with_no_sync_reports_only_the_profile(tmp_path, workspace):
    repo = make_repo(tmp_path)

    result = run("add", str(repo), "--target", "hermes", "--dry-run", "--no-sync")

    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "Dry run: nothing written." in text
    assert "Would sync" not in text
    assert not (workspace["project"] / "skill-bridge.yaml").exists()


def test_add_no_sync_writes_the_profile_only(tmp_path, workspace):
    repo = make_repo(tmp_path)

    result = run("add", str(repo), "--target", "hermes", "--no-sync")

    assert result.exit_code == 0, result.output
    assert "Next: skill-bridge sync --profile skills-repo" in flat(result.output)
    assert (workspace["project"] / "skill-bridge.yaml").is_file()
    assert not (workspace["home"] / ".hermes" / "skills").exists()


def test_add_keeps_other_profiles_and_the_default_profile(tmp_path, workspace):
    repo = make_repo(tmp_path)
    local_source = tmp_path / "local-source"
    local_source.mkdir()
    cfg_path = workspace["project"] / "skill-bridge.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "default_profile": "mine",
                "profiles": {
                    "mine": {
                        "sources": [{"format": "generic", "path": str(local_source)}],
                        "targets": [
                            {"format": "hermes", "path": str(tmp_path / "mine-out")}
                        ],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    result = run("add", str(repo), "--profile", "team", "--target", "hermes")

    assert result.exit_code == 0, result.output
    text = flat(result.output)
    assert "Wrote" in text
    assert "(profile 'team')" in text
    cfg = load_config(cfg_path)
    assert cfg.default_profile == "mine"
    assert set(cfg.profiles) == {"mine", "team"}
    assert cfg.profiles["mine"].sources[0].path == local_source.resolve()
    assert cfg.profiles["team"].name == "team"


def test_add_refuses_an_existing_profile_unless_forced(tmp_path, workspace):
    repo = make_repo(tmp_path)
    first = run("add", str(repo), "--target", "hermes")
    assert first.exit_code == 0, first.output
    built = workspace["home"] / ".hermes" / "skills" / "code-review" / "SKILL.md"
    assert "Read the diff." in built.read_text(encoding="utf-8")

    write_skill(repo, "skills/code-review", body="Second version.")
    commit_all(repo, "update code-review")
    again = run("add", str(repo), "--target", "hermes")

    assert again.exit_code == 1
    text = flat(again.output)
    assert "Profile 'skills-repo' already exists" in text
    assert "--force" in text
    assert "Read the diff." in built.read_text(encoding="utf-8")

    forced = run("add", str(repo), "--target", "hermes", "--force")

    assert forced.exit_code == 0, forced.output
    assert "Second version." in built.read_text(encoding="utf-8")


def test_add_reports_a_repository_without_skills_and_writes_no_config(
    tmp_path, workspace
):
    repo = tmp_path / "empty-repo"
    repo.mkdir()
    (repo / "README.md").write_text("# empty\n", encoding="utf-8")
    init_repo(repo)

    result = run("add", str(repo), "--target", "hermes")

    assert result.exit_code == 1
    assert "No SKILL.md found" in flat(result.output)
    assert not (workspace["project"] / "skill-bridge.yaml").exists()


@pytest.mark.parametrize(
    ("extra_args", "fragment"),
    [
        (("--path", "nope"), "has no directory 'nope'"),
        (("--ref", "nope"), "not a branch, tag or commit"),
    ],
)
def test_add_reports_a_bad_location_without_writing_config(
    tmp_path, workspace, extra_args, fragment
):
    repo = make_repo(tmp_path)

    result = run("add", str(repo), "--target", "hermes", *extra_args)

    assert result.exit_code == 1, result.output
    text = flat(result.output)
    assert fragment in text
    assert "Traceback" not in text
    assert not (workspace["project"] / "skill-bridge.yaml").exists()


def test_add_can_read_a_token_from_the_environment_without_saving_it(
    tmp_path, workspace, monkeypatch
):
    repo = make_repo(tmp_path)
    monkeypatch.setenv("SKILLS_TOKEN", "s3cret-token")

    result = run(
        "add",
        str(repo),
        "--target",
        "hermes",
        "--token-env",
        "SKILLS_TOKEN",
        "--token-user",
        "bot",
    )

    assert result.exit_code == 0, result.output
    raw = (workspace["project"] / "skill-bridge.yaml").read_text(encoding="utf-8")
    assert "token_env: SKILLS_TOKEN" in raw
    assert "token_user: bot" in raw
    assert "s3cret-token" not in raw
    assert "s3cret-token" not in result.output
    source = (
        load_config(workspace["project"] / "skill-bridge.yaml")
        .profiles["skills-repo"]
        .sources[0]
    )
    assert source.git is not None
    assert (source.git.token_env, source.git.token_user) == ("SKILLS_TOKEN", "bot")


def test_add_reports_an_unset_token_variable(tmp_path, workspace, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.delenv("MISSING_TOKEN", raising=False)

    result = run("add", str(repo), "--target", "hermes", "--token-env", "MISSING_TOKEN")

    assert result.exit_code == 1
    text = flat(result.output)
    assert "MISSING_TOKEN" in text
    assert "not set" in text
    assert not (workspace["project"] / "skill-bridge.yaml").exists()


def test_add_writes_a_shared_target_directory_once(tmp_path, workspace):
    repo = make_repo(tmp_path)

    result = run("add", str(repo), "--target", "codex", "--target", "amp")

    assert result.exit_code == 0, result.output
    assert "share a skill directory" in flat(result.output)
    profile = load_config(workspace["project"] / "skill-bridge.yaml").profiles[
        "skills-repo"
    ]
    assert [target.format for target in profile.targets] == [AgentFormat.CODEX]
    assert (
        profile.targets[0].path == (workspace["home"] / ".agents" / "skills").resolve()
    )
    assert (
        workspace["home"] / ".agents" / "skills" / "code-review" / "SKILL.md"
    ).is_file()


def test_add_can_sync_into_project_scope_and_a_custom_path(tmp_path, workspace):
    repo = make_repo(tmp_path)

    project_result = run("add", str(repo), "--target", "hermes", "--scope", "project")

    assert project_result.exit_code == 0, project_result.output
    profile = load_config(workspace["project"] / "skill-bridge.yaml").profiles[
        "skills-repo"
    ]
    assert (
        profile.targets[0].path
        == (workspace["project"] / ".hermes" / "skills").resolve()
    )
    assert (
        workspace["project"] / ".hermes" / "skills" / "code-review" / "SKILL.md"
    ).is_file()

    custom = tmp_path / "custom-out"
    custom_result = run(
        "add",
        str(repo),
        "--target",
        "hermes",
        "--to-path",
        str(custom),
        "--profile",
        "custom",
    )

    assert custom_result.exit_code == 0, custom_result.output
    custom_profile = load_config(workspace["project"] / "skill-bridge.yaml").profiles[
        "custom"
    ]
    assert custom_profile.targets[0].path == custom.resolve()
    assert custom_profile.targets[0].scope == "custom"
    assert (custom / "code-review" / "SKILL.md").is_file()


def test_add_uses_a_detected_harness_when_no_target_is_given(tmp_path, workspace):
    repo = make_repo(tmp_path)
    write_skill(workspace["home"], ".hermes/skills/local", name="local", body="Mine.")

    result = run("add", str(repo))

    assert result.exit_code == 0, result.output
    profile = load_config(workspace["project"] / "skill-bridge.yaml").profiles[
        "skills-repo"
    ]
    assert [target.format for target in profile.targets] == [AgentFormat.HERMES]
    assert (
        workspace["home"] / ".hermes" / "skills" / "code-review" / "SKILL.md"
    ).is_file()
    assert "Mine." in (
        workspace["home"] / ".hermes" / "skills" / "local" / "SKILL.md"
    ).read_text(encoding="utf-8")


def test_add_all_syncs_into_every_detected_harness(tmp_path, workspace):
    repo = make_repo(tmp_path)
    (workspace["home"] / ".hermes" / "skills").mkdir(parents=True)
    (workspace["home"] / ".claude" / "skills").mkdir(parents=True)

    result = run("add", str(repo), "--all")

    assert result.exit_code == 0, result.output
    profile = load_config(workspace["project"] / "skill-bridge.yaml").profiles[
        "skills-repo"
    ]
    assert {target.format for target in profile.targets} == {
        AgentFormat.CLAUDE_CODE,
        AgentFormat.HERMES,
    }
    for fmt in (AgentFormat.CLAUDE_CODE, AgentFormat.HERMES):
        assert (global_skill_root(fmt) / "code-review" / "SKILL.md").is_file()


def test_add_rejects_conflicting_or_incomplete_target_options(tmp_path, workspace):
    target_all = run(
        "add",
        "https://example.example/skills.git",
        "--target",
        "hermes",
        "--all",
    )
    assert target_all.exit_code == 2
    assert "not both" in flat(target_all.output)

    token_user = run(
        "add",
        "https://example.example/skills.git",
        "--target",
        "hermes",
        "--token-user",
        "bot",
    )
    assert token_user.exit_code == 2
    assert "--token-env" in flat(token_user.output)

    blank_profile = run(
        "add",
        "https://example.example/skills.git",
        "--target",
        "hermes",
        "--profile",
        "   ",
    )
    assert blank_profile.exit_code == 2
    assert "--profile" in flat(blank_profile.output)

    repo = make_repo(tmp_path)
    to_path = run(
        "add",
        str(repo),
        "--target",
        "hermes",
        "--target",
        "cursor",
        "--to-path",
        str(tmp_path / "out"),
    )
    assert to_path.exit_code == 2
    assert "--to-path" in flat(to_path.output)
    assert not (workspace["project"] / "skill-bridge.yaml").exists()


def test_discover_repository_narrows_to_the_folder_holding_the_skills(tmp_path):
    repo = make_repo(tmp_path, relative="skills/a", name="a")
    write_skill(repo, "skills/b", name="b", body="B.")

    layout = discover_repository(repo)

    assert layout.subdir == "skills"
    assert layout.names == ["a", "b"]


def test_discover_repository_keeps_the_root_when_skills_sit_at_the_top(tmp_path):
    repo = make_repo(tmp_path, relative="a", name="a")
    write_skill(repo, "b", name="b", body="B.")

    layout = discover_repository(repo)

    assert layout.subdir is None
    assert layout.names == ["a", "b"]


def test_discover_repository_falls_back_to_openagents_for_mixed_hints(tmp_path):
    repo = make_repo(
        tmp_path, relative="skills/a", name="a", extra="argument-hint: demo\n"
    )
    write_skill(
        repo,
        "skills/b",
        name="b",
        body="B.",
        extra="disable-model-invocation: true\n",
    )

    layout = discover_repository(repo)

    assert layout.source_format is AgentFormat.OPENAGENTS


def test_discover_repository_names_an_unreadable_skill_by_its_folder(tmp_path):
    repo = make_repo(tmp_path, relative="skills/good", name="good")
    bad = repo / "skills" / "bad"
    bad.mkdir(parents=True)
    (bad / "SKILL.md").write_text("---\nname: [bad\n---\n", encoding="utf-8")

    layout = discover_repository(repo)

    assert layout.names == ["bad", "good"]


def test_discover_repository_refuses_a_checkout_without_skills(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()

    with pytest.raises(AddError, match="No SKILL.md found"):
        discover_repository(empty, label="https://example.test/empty.git")
