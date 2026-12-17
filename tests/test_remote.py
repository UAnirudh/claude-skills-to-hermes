"""Git sources: skills read from a repository instead of a harness directory.

A team that keeps its skills in one repository should not have to clone it by
hand and keep the clone somewhere a profile points at. These tests build real
repositories in temporary directories — no network — and check the checkout,
the refresh, the failure messages and the whole sync that reads them.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import warnings
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge import cache, remote, watch
from skill_bridge.cache import CACHE_ENV, cache_root
from skill_bridge.cli import main
from skill_bridge.config import (
    BridgeConfig,
    SkillLocation,
    SyncProfile,
    _dedupe_locations,
    load_config,
    save_config,
    update_auto_import_config,
)
from skill_bridge.diff import diff_profile
from skill_bridge.doctor import STALE, UNFETCHED, diagnose
from skill_bridge.locking import LockTimeout
from skill_bridge.models import AgentFormat
from skill_bridge.provenance import read_marker
from skill_bridge.prune import pending_fetch, plan_removals, source_disappeared
from skill_bridge.remote import (
    GitSource,
    RemoteError,
    _ssh_env,
    checkout,
    checkout_dir,
    checkout_lock,
)
from skill_bridge.sync import collect_source_skills, run_sync, sync_profile
from skill_bridge.watch import SkillWatchHandler, watch_roots

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")

SKILL = """---
name: code-review
description: Review a change before it lands.
---

# Review

{body}
"""


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def make_repo(root: Path, *, body: str = "Read the diff.") -> Path:
    """A repository with one skill at ``skills/code-review``."""
    repo = root / "skills-repo"
    skill = repo / "skills" / "code-review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(SKILL.format(body=body), encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add code-review")
    return repo


def commit_change(repo: Path, body: str) -> None:
    (repo / "skills" / "code-review" / "SKILL.md").write_text(
        SKILL.format(body=body), encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "rewrite the skill")


LOCK_HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from skill_bridge.locking import exclusive_run

    with exclusive_run(Path(sys.argv[1]), wait=0):
        print("ready", flush=True)
        time.sleep(float(sys.argv[2]))
    """
)


def hold_checkout(source: GitSource) -> subprocess.Popen:
    """A separate process holding this checkout's lock until it is stopped."""
    process = subprocess.Popen(
        [sys.executable, "-c", LOCK_HOLDER, str(checkout_lock(source)), "60"],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready"
    return process


def stop_holder(process: subprocess.Popen) -> None:
    process.terminate()
    process.wait(timeout=30)
    if process.stdout is not None:
        process.stdout.close()


def has_ref(repo: Path, ref: str) -> bool:
    """Whether ``ref`` still resolves in a checkout, packed or loose."""
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            cwd=repo,
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )


def read_skill(path: Path) -> str:
    return (path / "code-review" / "SKILL.md").read_text(encoding="utf-8")


def write_profile(
    root: Path,
    *,
    sources: list[dict],
    targets: list[dict],
    name: str = "default",
    **extra: object,
) -> Path:
    path = root / "skill-bridge.yaml"
    profile: dict[str, object] = {"sources": sources, "targets": targets, **extra}
    path.write_text(
        yaml.safe_dump(
            {"default_profile": name, "profiles": {name: profile}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return path


def git_source(url: str | Path, **kwargs) -> GitSource:
    return GitSource.parse(str(url), **kwargs)


# --- the source description ------------------------------------------------


def test_a_source_names_a_url_ref_and_folder():
    source = GitSource.parse(
        "https://github.com/acme/skills.git", ref="v2", subdir="skills/"
    )
    assert source.url == "https://github.com/acme/skills.git"
    assert source.ref == "v2"
    assert source.subdir == "skills"
    assert source.label == "https://github.com/acme/skills.git#v2 (skills)"


def test_a_hash_selects_the_ref():
    source = GitSource.parse("https://github.com/acme/skills#main")
    assert (source.url, source.ref) == ("https://github.com/acme/skills", "main")


def test_a_mapping_carries_the_ref_and_folder():
    source = GitSource.parse(
        {"git": "ssh://git@example.com/s.git", "ref": "dev", "path": "skills"}
    )
    assert source == GitSource("ssh://git@example.com/s.git", "dev", "skills")


def test_a_source_cannot_read_outside_its_checkout():
    with pytest.raises(RemoteError, match="inside the repository"):
        GitSource.parse("https://example.com/s.git", subdir="../elsewhere")


def test_a_source_needs_a_repository():
    with pytest.raises(RemoteError, match="needs a repository URL"):
        GitSource.parse("")


# --- checking a repository out ---------------------------------------------


def test_a_subdir_symlink_cannot_read_outside_the_checkout(tmp_path):
    secret = tmp_path / "outside" / "code-review"
    secret.mkdir(parents=True)
    (secret / "SKILL.md").write_text(SKILL.format(body="Secret."), encoding="utf-8")
    repo = tmp_path / "skills-repo"
    repo.mkdir()
    try:
        (repo / "escape").symlink_to(secret.parent)
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")
    (repo / "README.md").write_text("# skills\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "add a linked folder")

    with pytest.raises(RemoteError, match="outside the checkout") as caught:
        checkout(git_source(repo, subdir="escape"))

    assert "escape" in str(caught.value)


def test_a_subdir_symlink_inside_the_checkout_still_works(tmp_path):
    repo = make_repo(tmp_path)
    try:
        (repo / "alias").symlink_to("skills")
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "alias the skills folder")

    path = checkout(git_source(repo, subdir="alias"))

    assert "Read the diff." in read_skill(path)
    assert path == path.resolve()
    assert path.name == "skills"


def test_a_repository_is_checked_out_into_the_cache(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")

    path = checkout(source)

    assert path == (checkout_dir(source) / "skills").resolve()
    assert path.is_dir()
    assert (path / "code-review" / "SKILL.md").is_file()


def test_a_folder_is_selected_inside_the_checkout(tmp_path):
    repo = make_repo(tmp_path)
    path = checkout(git_source(repo, subdir="skills/code-review"))
    assert (path / "SKILL.md").is_file()


def test_the_checkout_is_reused_until_it_is_refreshed(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    first = checkout(source)

    commit_change(repo, "Rewritten instructions.")
    again = checkout(source)

    assert again == first
    assert "Rewritten" not in read_skill(again)


def test_refreshing_moves_the_checkout_to_the_new_commit(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)

    commit_change(repo, "Rewritten instructions.")
    refreshed = checkout(source, refresh=True)

    assert "Rewritten instructions." in read_skill(refreshed)


def test_a_tag_pins_the_checkout(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "tag", "v1")
    commit_change(repo, "Only on main.")
    source = git_source(repo, ref="v1", subdir="skills")

    assert "Only on main." not in read_skill(checkout(source))
    # Refreshing re-reads the tag rather than following the branch.
    assert "Only on main." not in read_skill(checkout(source, refresh=True))


def test_a_branch_ref_follows_that_branch(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "next")
    commit_change(repo, "Written on next.")

    path = checkout(git_source(repo, ref="next", subdir="skills"))

    assert "Written on next." in read_skill(path)


def test_a_refresh_drops_a_branch_the_repository_deleted(tmp_path):
    """A deleted branch must not keep feeding sync from a stale origin ref.

    A plain `git fetch` leaves `origin/next` in place after the branch is gone,
    so the ref kept resolving and sync went on converting content the
    repository no longer has. The refresh prunes those refs, so the profile
    reports the ref as unknown instead.
    """
    repo = make_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "next")
    commit_change(repo, "Written on next.")
    git(repo, "checkout", "-q", "main")
    source = git_source(repo, ref="next", subdir="skills")
    path = checkout(source)
    assert "Written on next." in read_skill(path)

    git(repo, "branch", "-D", "next")
    # The old behaviour: the checkout still holds the deleted branch.
    assert has_ref(path.parent, "origin/next")

    with pytest.raises(RemoteError, match="not a branch, tag or commit"):
        checkout(source, refresh=True)
    assert not has_ref(path.parent, "origin/next")


def test_a_refresh_drops_a_deleted_branch_the_clone_had_checked_out(tmp_path):
    """Pruning the remote ref is not enough: the clone kept a local branch.

    A clone makes a local branch out of the ref it checks out, and that branch
    outlives the remote branch. When the repository deleted it, the profile
    went on reading its last commit instead of reporting the ref as unknown.
    """
    repo = make_repo(tmp_path)
    git(repo, "checkout", "-q", "-b", "next")
    commit_change(repo, "Written on next.")
    source = git_source(repo, ref="next", subdir="skills")
    path = checkout(source)
    assert "Written on next." in read_skill(path)

    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-D", "next")
    assert has_ref(path.parent, "next")

    with pytest.raises(RemoteError, match="not a branch, tag or commit"):
        checkout(source, refresh=True)
    assert not has_ref(path.parent, "next")


def test_a_refresh_drops_a_tag_the_repository_deleted(tmp_path):
    """`fetch --prune` drops branches but not tags, so a deleted tag survived."""
    repo = make_repo(tmp_path)
    git(repo, "tag", "v1")
    source = git_source(repo, ref="v1", subdir="skills")
    path = checkout(source)
    assert has_ref(path.parent, "v1")

    git(repo, "tag", "-d", "v1")

    with pytest.raises(RemoteError, match="not a branch, tag or commit"):
        checkout(source, refresh=True)
    assert not has_ref(path.parent, "v1")


def test_a_commit_ref_can_be_read(tmp_path):
    repo = make_repo(tmp_path)
    first = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    commit_change(repo, "Later work on main.")

    path = checkout(git_source(repo, ref=first, subdir="skills"))

    assert "Later work" not in read_skill(path)


def test_two_refs_of_one_repository_are_two_checkouts(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "tag", "v1")
    commit_change(repo, "Only on main.")
    old = git_source(repo, ref="v1", subdir="skills")
    new = git_source(repo, ref="main", subdir="skills")

    assert checkout_dir(old) != checkout_dir(new)
    assert "Read the diff." in read_skill(checkout(old))
    assert "Only on main." in read_skill(checkout(new))


def test_reading_one_ref_does_not_move_another(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "tag", "v1")
    commit_change(repo, "Only on main.")
    on_main = checkout(git_source(repo, ref="main", subdir="skills"))

    checkout(git_source(repo, ref="v1", subdir="skills"))

    # The other ref's working tree was never touched, so `watch` — which does
    # not fetch — keeps reading what its own checkout holds.
    assert "Only on main." in read_skill(on_main)


def test_the_default_branch_and_a_named_ref_do_not_share_a_checkout(tmp_path):
    repo = make_repo(tmp_path)
    plain = git_source(repo, subdir="skills")
    named = git_source(repo, ref="main", subdir="skills")

    assert checkout_dir(plain) != checkout_dir(named)
    assert checkout_dir(plain).name.startswith("skills-repo-")
    assert "main" in checkout_dir(named).name


def test_a_folder_that_is_not_there_names_the_repository(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(RemoteError, match="no directory 'skills/nope'"):
        checkout(git_source(repo, subdir="skills/nope"))


def test_an_unknown_ref_is_reported(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(RemoteError, match="not a branch, tag or commit"):
        checkout(git_source(repo, ref="no-such-ref"))


def test_a_missing_repository_is_reported(tmp_path):
    with pytest.raises(RemoteError, match="git clone failed"):
        checkout(git_source(tmp_path / "not-a-repository"))


def test_a_missing_repository_error_names_the_reason_not_gits_footer(tmp_path):
    with pytest.raises(RemoteError) as caught:
        checkout(git_source(tmp_path / "not-a-repository"))

    message = str(caught.value)
    assert "not-a-repository" in message
    assert "and the repository exists" not in message

    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)
    repo.rename(tmp_path / "moved-away")
    failures = []
    checkout(source, refresh=True, failures=failures)

    message = str(failures[0].error)
    assert "does not appear to be a git repository" in message
    assert "and the repository exists" not in message


def test_a_denied_ssh_key_says_so_and_adds_the_hint(tmp_path, monkeypatch):
    fake = tmp_path / "fake-ssh.py"
    fake.write_text(
        "import sys\n"
        "sys.stderr.write('git@example.invalid: Permission denied (publickey).\\n')\n"
        "sys.exit(255)\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.setenv("GIT_SSH_COMMAND", f'"{sys.executable}" "{fake}"')

    with pytest.raises(RemoteError) as caught:
        checkout(GitSource.parse("ssh://git@example.invalid/skills.git"))

    message = str(caught.value)
    assert "Permission denied (publickey)" in message
    assert "private repository needs credentials" in message
    assert "and the repository exists" not in message


def test_a_git_command_that_times_out_says_how_long_it_waited(monkeypatch):
    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(["git", "clone"], 300)

    monkeypatch.setattr("skill_bridge.remote.subprocess.run", slow)

    with pytest.raises(RemoteError) as caught:
        checkout(git_source("https://example.invalid/s.git"))

    message = str(caught.value)
    assert "git clone did not finish within 300s" in message
    assert "network may be down" in message


def test_git_missing_from_path_is_explained(monkeypatch):
    monkeypatch.setattr("skill_bridge.remote.shutil.which", lambda name: None)
    with pytest.raises(RemoteError, match="needs git on PATH"):
        checkout(git_source("https://example.invalid/skills.git"))


def test_an_unreachable_remote_keeps_the_last_checkout(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    first = checkout(source)
    # Moved rather than deleted: git leaves read-only files behind, and a
    # rename reproduces the same thing (a URL that no longer resolves) without
    # depending on the platform's permission rules.
    repo.rename(tmp_path / "moved-away")

    with pytest.warns(RuntimeWarning, match="Using the checkout"):
        path = checkout(source, refresh=True)

    assert path == first
    assert "Read the diff." in read_skill(path)


def test_a_half_written_checkout_is_replaced(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    dest = checkout_dir(source)
    dest.mkdir(parents=True)
    (dest / "leftover.txt").write_text("stale", encoding="utf-8")

    path = checkout(source)

    assert (path / "code-review" / "SKILL.md").is_file()
    assert not (dest / "leftover.txt").exists()


def test_a_checkout_is_never_evicted_with_the_conversion_cache(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    path = checkout(source)

    monkeypatch.setattr(cache, "MAX_BYTES", 0)
    monkeypatch.setattr(cache, "MAX_ENTRIES", 0)
    cache._evict(cache_root())

    assert (path / "code-review" / "SKILL.md").is_file()


# --- profiles --------------------------------------------------------------


def test_a_source_can_be_a_repository(tmp_path):
    loc = SkillLocation.from_dict(
        {
            "format": "claude-code",
            "git": "https://github.com/acme/skills.git",
            "ref": "main",
            "path": "skills",
        },
        project=tmp_path,
    )
    assert loc.git == GitSource("https://github.com/acme/skills.git", "main", "skills")
    assert loc.scope == "remote"
    assert (
        loc.describe() == "claude-code:https://github.com/acme/skills.git#main (skills)"
    )


def test_a_target_cannot_be_a_repository(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": "https://example.com/s.git"}],
        targets=[{"format": "hermes", "git": "https://example.com/t.git"}],
    )
    with pytest.raises(ValueError, match="only for sources"):
        load_config(path)


def test_two_repositories_are_not_deduped(tmp_path):
    one = SkillLocation(
        format=AgentFormat.CLAUDE_CODE,
        path=Path("."),
        scope="remote",
        git=GitSource("https://example.com/one.git"),
    )
    two = SkillLocation(
        format=AgentFormat.CLAUDE_CODE,
        path=Path("."),
        scope="remote",
        git=GitSource("https://example.com/two.git"),
    )
    assert _dedupe_locations([one, two]) == [one, two]


def test_a_repository_survives_a_config_round_trip(tmp_path):
    profile = SyncProfile(
        name="default",
        sources=[
            SkillLocation(
                format=AgentFormat.CLAUDE_CODE,
                path=Path("."),
                scope="remote",
                git=GitSource("https://example.com/s.git", "main", "skills"),
            )
        ],
        targets=[
            SkillLocation(
                format=AgentFormat.HERMES, path=tmp_path / "out", scope="custom"
            )
        ],
    )
    path = save_config(
        BridgeConfig(profiles={"default": profile}, default_profile="default"),
        tmp_path / "skill-bridge.yaml",
    )

    loaded = load_config(path).profiles["default"].sources[0]

    assert loaded.git == GitSource("https://example.com/s.git", "main", "skills")
    assert "git: https://example.com/s.git" in path.read_text(encoding="utf-8")


# --- syncing from one ------------------------------------------------------


def test_sync_converts_the_skills_in_a_repository(tmp_path):
    repo = make_repo(tmp_path)
    target = tmp_path / "hermes"
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(target)}],
    )

    results = sync_profile(load_config(path).get_profile(None))

    assert [result.skill_name for result in results] == ["code-review"]
    assert (target / "code-review" / "SKILL.md").is_file()


def test_sync_picks_up_a_change_pushed_to_the_repository(tmp_path):
    repo = make_repo(tmp_path)
    target = tmp_path / "hermes"
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(target)}],
    )
    profile = load_config(path).get_profile(None)
    sync_profile(profile)

    commit_change(repo, "Rewritten instructions.")
    sync_profile(load_config(path).get_profile(None))

    assert "Rewritten instructions." in (target / "code-review" / "SKILL.md").read_text(
        encoding="utf-8"
    )


def test_two_profiles_can_read_two_refs_of_one_repository(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "tag", "v1")
    commit_change(repo, "Only on main.")
    path = tmp_path / "skill-bridge.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "default_profile": "old",
                "profiles": {
                    "old": {
                        "sources": [
                            {
                                "format": "claude-code",
                                "git": str(repo),
                                "ref": "v1",
                                "path": "skills",
                            }
                        ],
                        "targets": [
                            {"format": "hermes", "path": str(tmp_path / "old")}
                        ],
                    },
                    "new": {
                        "sources": [
                            {
                                "format": "claude-code",
                                "git": str(repo),
                                "ref": "main",
                                "path": "skills",
                            }
                        ],
                        "targets": [
                            {"format": "hermes", "path": str(tmp_path / "new")}
                        ],
                    },
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    run_sync("old", path)
    run_sync("new", path)
    run_sync("old", path)

    assert "Read the diff." in read_skill(tmp_path / "old")
    assert "Only on main." in read_skill(tmp_path / "new")


def test_watch_roots_include_the_checkout(tmp_path):
    repo = make_repo(tmp_path)
    profile = SyncProfile(
        name="default",
        source=SkillLocation.from_dict(
            {"format": "claude-code", "git": str(repo), "path": "skills"}
        ),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=tmp_path / "out")],
    )

    roots = watch_roots(profile)

    assert roots == [(checkout_dir(git_source(repo)) / "skills").resolve()]


# --- one lock per checkout ------------------------------------------------


def test_a_clone_takes_the_checkouts_lock(tmp_path):
    """Two runs must not clone the same repository into one folder at once."""
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    holder = hold_checkout(source)
    try:
        with pytest.raises(LockTimeout) as caught:
            checkout(source, lock_wait=0)
    finally:
        stop_holder(holder)

    assert "another skill-bridge run" in str(caught.value)
    assert not (checkout_dir(source) / ".git").is_dir()


def test_a_refresh_takes_the_checkouts_lock(tmp_path):
    """A sync and a fetch must not update one checkout at the same time."""
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)
    commit_change(repo, "Rewritten instructions.")
    holder = hold_checkout(source)
    try:
        with pytest.raises(LockTimeout):
            checkout(source, refresh=True, lock_wait=0)
    finally:
        stop_holder(holder)

    # The refresh never ran, so the next run finds the old content.
    assert "Rewritten" not in read_skill(checkout(source))


def test_two_refs_of_one_repository_take_different_locks(tmp_path):
    repo = make_repo(tmp_path)
    git(repo, "tag", "v1")

    assert checkout_lock(git_source(repo, ref="v1")) != checkout_lock(git_source(repo))
    assert checkout_lock(git_source(repo)).suffix == ".lock"
    assert (
        checkout_lock(git_source(repo)).parent == checkout_dir(git_source(repo)).parent
    )


def test_sync_reports_a_busy_checkout_lock(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    config = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )
    holder = hold_checkout(source)
    try:
        with pytest.raises(LockTimeout):
            run_sync(config_path=config, lock_wait=0)
    finally:
        stop_holder(holder)


def test_fetch_reports_a_busy_checkout_lock(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )
    holder = hold_checkout(source)
    try:
        result = CliRunner().invoke(
            main, ["fetch", "-c", str(path), "--lock-timeout", "0"]
        )
    finally:
        stop_holder(holder)

    assert result.exit_code == 1, result.output
    text = " ".join(result.output.split())
    assert "another skill-bridge run" in text
    assert "Traceback" not in text


# --- the CLI ---------------------------------------------------------------


def test_fetch_prints_where_the_checkout_landed(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    result = CliRunner().invoke(main, ["fetch", "-c", str(path)])

    assert result.exit_code == 0, result.output
    assert "1 git source(s) ready" in result.output
    assert (checkout_dir(git_source(repo)) / "skills" / "code-review").is_dir()


def test_fetch_says_when_a_profile_has_no_repositories(tmp_path):
    (tmp_path / "local").mkdir()
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "path": str(tmp_path / "local")}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    result = CliRunner().invoke(main, ["fetch", "-c", str(path)])

    assert result.exit_code == 0, result.output
    assert "has no git sources" in result.output


def test_fetch_reports_a_ref_that_does_not_resolve(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[
            {"format": "claude-code", "git": str(repo), "ref": "nope", "path": "skills"}
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    result = CliRunner().invoke(main, ["fetch", "-c", str(path)])

    assert result.exit_code == 1
    assert "not a branch, tag or commit" in result.output


def test_sync_reports_a_repository_it_cannot_read(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[
            {"format": "claude-code", "git": str(tmp_path / "gone"), "path": "skills"}
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    result = CliRunner().invoke(main, ["sync", "-c", str(path)])

    assert result.exit_code == 1
    assert "git clone failed" in result.output


# --- credentials -----------------------------------------------------------


def test_a_token_in_the_url_is_not_part_of_the_source():
    source = GitSource.parse("https://ghp_secretvalue@github.com/acme/skills.git")

    assert source.url == "https://github.com/acme/skills.git"
    assert (source.username, source.password) == ("ghp_secretvalue", "")
    assert "ghp_secretvalue" not in source.label
    assert "ghp_secretvalue" not in repr(source)


def test_a_source_built_by_hand_also_hides_its_token():
    source = GitSource("https://ghp_secretvalue@example.com/s.git")

    assert source.url == "https://example.com/s.git"
    assert source.username == "ghp_secretvalue"


def test_a_user_and_password_are_lifted_out_of_the_url():
    source = GitSource.parse("https://bot:tok3n@github.com/acme/skills.git#main")

    assert (source.url, source.ref) == ("https://github.com/acme/skills.git", "main")
    assert (source.username, source.password) == ("bot", "tok3n")
    assert "tok3n" not in source.label


def test_an_ssh_user_is_not_a_credential():
    source = GitSource.parse("ssh://git@example.com/s.git")

    assert source.url == "ssh://git@example.com/s.git"
    assert (source.username, source.password) == (None, None)


def test_a_source_without_credentials_is_unchanged():
    source = GitSource.parse("https://github.com/acme/skills.git")

    assert (source.username, source.password) == (None, None)
    assert source.config_url == source.url


def test_a_profile_header_does_not_name_a_token(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": "https://ghp_secretvalue@example.com/s.git",
                "path": "skills",
            }
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    loc = load_config(path).profiles["default"].sources[0]

    assert loc.git is not None
    assert "ghp_secretvalue" not in loc.describe()
    assert loc.describe() == "claude-code:https://example.com/s.git (skills)"


def test_two_tokens_to_one_repository_are_one_source():
    one = GitSource.parse("https://alice@example.com/s.git")
    two = GitSource.parse("https://bob@example.com/s.git")

    assert one == two
    assert checkout_dir(one) == checkout_dir(two)
    assert (
        len(
            _dedupe_locations(
                [
                    SkillLocation(
                        format=AgentFormat.CLAUDE_CODE,
                        path=Path("."),
                        scope="remote",
                        git=one,
                    ),
                    SkillLocation(
                        format=AgentFormat.CLAUDE_CODE,
                        path=Path("."),
                        scope="remote",
                        git=two,
                    ),
                ]
            )
        )
        == 1
    )


def test_rewriting_a_config_keeps_the_credentials_in_the_file(tmp_path):
    profile = SyncProfile(
        name="default",
        sources=[
            SkillLocation(
                format=AgentFormat.CLAUDE_CODE,
                path=Path("."),
                scope="remote",
                git=GitSource.parse(
                    "https://ghp_secretvalue@example.com/s.git", ref="main"
                ),
            )
        ],
        targets=[
            SkillLocation(
                format=AgentFormat.HERMES, path=tmp_path / "out", scope="custom"
            )
        ],
    )
    path = save_config(
        BridgeConfig(profiles={"default": profile}, default_profile="default"),
        tmp_path / "skill-bridge.yaml",
    )

    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert (
        written["profiles"]["default"]["sources"][0]["git"]
        == "https://ghp_secretvalue@example.com/s.git"
    )

    loaded = load_config(path).profiles["default"].sources[0]

    assert loaded.git is not None
    assert loaded.git.url == "https://example.com/s.git"
    assert loaded.git.username == "ghp_secretvalue"


def serve_auth_repo(tmp_path, *, userinfo: str = "bot:tok3n"):
    """A dumb-HTTP git server that answers only with the right credentials."""
    repo = make_repo(tmp_path)
    served = tmp_path / "served"
    bare = served / "repo.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--quiet", "--bare", str(repo), str(bare)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "update-server-info"], cwd=bare, check=True, capture_output=True
    )
    expected = "basic " + base64.b64encode(userinfo.encode("utf-8")).decode("ascii")

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(served), **kwargs)

        def _allowed(self) -> bool:
            # The scheme is case-insensitive, and the two paths differ: a
            # header git was handed says `basic`, while git writes `Basic`
            # itself for credentials it got from a helper.
            header = self.headers.get("Authorization") or ""
            if header.lower() == expected.lower():
                return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="skills"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self):
            if self._allowed():
                super().do_GET()

        def do_HEAD(self):
            if self._allowed():
                super().do_HEAD()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/repo.git"


def test_a_clone_authenticates_without_storing_the_token(tmp_path):
    server, url = serve_auth_repo(tmp_path)
    try:
        source = GitSource.parse(url.replace("http://", "http://bot:tok3n@"))
        path = checkout(source)
    finally:
        server.shutdown()
        server.server_close()

    assert read_skill(path / "skills")
    store = (checkout_dir(source) / ".git" / "config").read_text(encoding="utf-8")
    assert "tok3n" not in store
    assert url in store


def test_a_rejected_token_is_not_printed(tmp_path):
    server, url = serve_auth_repo(tmp_path)
    try:
        source = GitSource.parse(url.replace("http://", "http://bot:wrongtoken@"))
        with pytest.raises(RemoteError) as caught:
            checkout(source)
    finally:
        server.shutdown()
        server.server_close()

    assert "wrongtoken" not in str(caught.value)


def test_a_rejected_token_fails_instead_of_asking_a_helper(tmp_path, monkeypatch):
    """A sync fails on a rejected token; it never asks a helper to prompt."""
    server, url = serve_auth_repo(tmp_path)
    asked, prompted = tmp_path / "asked", tmp_path / "prompted"
    helper = tmp_path / "helper.py"
    # A helper standing in for Git Credential Manager, which answers a 401 by
    # opening its own window: this one records the prompt instead, because a
    # test cannot click a window, and exits as a helper with no credentials.
    helper.write_text(
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['FAKE_HELPER_ASKED']).write_text('asked')\n"
        "config = subprocess.run(\n"
        "    ['git', 'config', '--get', 'credential.interactive'],\n"
        "    capture_output=True,\n"
        "    text=True,\n"
        ")\n"
        "if config.stdout.strip() != 'false':\n"
        "    Path(os.environ['FAKE_HELPER_PROMPTED']).write_text('prompted')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_HELPER_ASKED", str(asked))
    monkeypatch.setenv("FAKE_HELPER_PROMPTED", str(prompted))
    # Resetting the list first drops whatever helper this machine has, so the
    # test checks the code's own config rather than the machine's helper.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", f'!"{sys.executable}" "{helper}"')
    out = tmp_path / "hermes"
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": url.replace("http://", "http://bot:wrongtoken@"),
                "path": "skills",
            }
        ],
        targets=[{"format": "hermes", "path": str(out)}],
    )
    try:
        with pytest.raises(RemoteError) as caught:
            run_sync("default", path)
    finally:
        server.shutdown()
        server.server_close()

    assert asked.is_file(), "the helper was never consulted"
    assert not prompted.exists(), "the sync asked a helper to prompt"
    assert "wrongtoken" not in str(caught.value)
    assert not out.exists()


def test_a_helper_can_still_answer_with_its_credentials(tmp_path, monkeypatch):
    """The setting only stops a helper asking; one that knows still answers."""
    server, url = serve_auth_repo(tmp_path)
    helper = tmp_path / "helper.py"
    helper.write_text(
        "import sys\nsys.stdout.write('username=bot\\npassword=tok3n\\n')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", f'!"{sys.executable}" "{helper}"')
    try:
        path = checkout(GitSource.parse(url, subdir="skills"))
    finally:
        server.shutdown()
        server.server_close()

    assert read_skill(path)


def test_ssh_is_told_not_to_prompt(monkeypatch):
    """A passphrase or host-key question would wait: ssh must fail instead."""
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)

    env = _ssh_env()

    assert "BatchMode=yes" in env["GIT_SSH_COMMAND"]


def test_a_users_ssh_command_keeps_its_own_options(monkeypatch):
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i ~/.ssh/work")

    env = _ssh_env()

    assert env["GIT_SSH_COMMAND"] == "ssh -i ~/.ssh/work -o BatchMode=yes"


def test_an_ssh_remote_runs_ssh_with_batch_mode(tmp_path, monkeypatch):
    """A clone over ssh hands ssh BatchMode, so it cannot stop to ask."""
    args = tmp_path / "ssh-args"
    fake = tmp_path / "fake-ssh.py"
    fake.write_text(
        "import os, sys\n"
        "open(os.environ['FAKE_SSH_ARGS'], 'w', encoding='utf-8')"
        ".write(' '.join(sys.argv[1:]))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_SSH_ARGS", str(args))
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.setenv("GIT_SSH_COMMAND", f'"{sys.executable}" "{fake}"')

    with pytest.raises(RemoteError) as caught:
        checkout(GitSource.parse("ssh://git@example.invalid/skills.git"))

    assert "BatchMode=yes" in args.read_text(encoding="utf-8")
    assert "did not finish" not in str(caught.value)


def test_a_token_can_be_read_from_the_environment(tmp_path, monkeypatch):
    server, url = serve_auth_repo(tmp_path, userinfo="tok3n:")
    monkeypatch.setenv("SKILLS_TOKEN", "tok3n")
    try:
        source = GitSource.parse(url, token_env="SKILLS_TOKEN")
        path = checkout(source)
    finally:
        server.shutdown()
        server.server_close()

    assert read_skill(path / "skills")
    store = (checkout_dir(source) / ".git" / "config").read_text(encoding="utf-8")
    assert "tok3n" not in store


def test_a_token_can_be_sent_with_a_username(tmp_path, monkeypatch):
    server, url = serve_auth_repo(tmp_path, userinfo="bot:tok3n")
    monkeypatch.setenv("SKILLS_TOKEN", "tok3n")
    try:
        source = GitSource.parse(url, token_env="SKILLS_TOKEN", token_user="bot")
        path = checkout(source)
    finally:
        server.shutdown()
        server.server_close()

    assert read_skill(path / "skills")


def test_an_unset_token_variable_is_named_in_the_error(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.delenv("SKILLS_TOKEN", raising=False)

    with pytest.raises(RemoteError) as caught:
        checkout(GitSource.parse(str(repo), token_env="SKILLS_TOKEN"))

    assert "SKILLS_TOKEN" in str(caught.value)
    assert "not set" in str(caught.value)


def test_a_token_cannot_come_from_the_url_and_the_environment():
    with pytest.raises(RemoteError, match="not both"):
        GitSource.parse(
            "https://ghp_secretvalue@example.com/s.git", token_env="GITHUB_TOKEN"
        )


def test_a_token_user_needs_a_token_variable():
    with pytest.raises(RemoteError, match="token_env"):
        GitSource.parse("https://example.com/s.git", token_user="oauth2")


def test_a_token_variable_round_trips_through_a_profile(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secretvalue")
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": "https://example.com/s.git",
                "token_env": "GITHUB_TOKEN",
                "token_user": "oauth2",
            }
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )
    loaded = load_config(path).profiles["default"].sources[0]

    assert loaded.git is not None
    assert (loaded.git.token_env, loaded.git.token_user) == ("GITHUB_TOKEN", "oauth2")
    assert loaded.git.config_url == "https://example.com/s.git"

    again = save_config(load_config(path), tmp_path / "again.yaml")
    text = again.read_text(encoding="utf-8")
    assert "token_env: GITHUB_TOKEN" in text
    assert "token_user: oauth2" in text
    assert "ghp_secretvalue" not in text


# --- where a copy came from ------------------------------------------------


def sync_one(repo: Path, tmp_path: Path, *, ref: str | None = None) -> Path:
    """Sync ``repo`` into ``tmp_path/target`` and return that directory."""
    target = tmp_path / "target"
    source: dict[str, str] = {
        "format": "claude-code",
        "git": str(repo),
        "path": "skills",
    }
    if ref:
        source["ref"] = ref
    path = write_profile(
        tmp_path,
        sources=[source],
        targets=[{"format": "hermes", "path": str(target)}],
    )
    sync_profile(load_config(path).get_profile(None))
    return target


def lose_the_checkout(tmp_path: Path, repo: Path, *, ref: str | None = None) -> None:
    """Make the cache look like a machine that never fetched it.

    Renamed rather than removed: git leaves read-only files behind on Windows,
    and the point is that the path is not there any more.
    """
    checkout_dir(git_source(repo, ref=ref)).rename(tmp_path / "checked-out-away")


def head_of(repo: Path) -> str:
    """The commit a repository is at."""
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_a_copy_records_the_repository_it_came_from(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)

    origin = read_marker(target / "code-review")["source-git"]

    assert origin == {
        "url": str(repo),
        "path": "skills/code-review",
        "commit": head_of(repo),
    }


def test_the_origin_records_the_ref_too(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path, ref="main")

    origin = read_marker(target / "code-review")["source-git"]

    assert origin["ref"] == "main"
    assert origin["url"] == str(repo)


def test_the_recorded_commit_follows_the_branch(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    first = head_of(repo)
    commit_change(repo, "New instructions.")

    sync_one(repo, tmp_path)

    origin = read_marker(target / "code-review")["source-git"]
    assert origin["commit"] == head_of(repo)
    assert origin["commit"] != first


def test_a_missing_checkout_is_waiting_rather_than_stale(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    copy = target / "code-review"
    lose_the_checkout(tmp_path, repo)

    assert pending_fetch(copy) == checkout_dir(git_source(repo)).resolve()
    assert source_disappeared(copy) is None


def test_prune_leaves_a_copy_waiting_for_its_repository(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    lose_the_checkout(tmp_path, repo)

    plan = plan_removals([SkillLocation(format=AgentFormat.HERMES, path=target)])

    assert plan.items == []
    assert [path.name for path in plan.pending] == ["code-review"]
    assert (target / "code-review" / "SKILL.md").is_file()


def test_doctor_calls_a_missing_checkout_not_fetched(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    lose_the_checkout(tmp_path, repo)

    report = diagnose([SkillLocation(format=AgentFormat.HERMES, path=target)])

    assert [finding.kind for finding in report.findings] == [UNFETCHED]
    assert str(repo) in report.findings[0].detail
    # Not drift: nothing here proves the copy is behind its source.
    assert report.drift == []


def test_fetching_makes_the_same_copy_compare_normally(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    lose_the_checkout(tmp_path, repo)
    locations = [SkillLocation(format=AgentFormat.HERMES, path=target)]
    assert diagnose(locations).of_kind(UNFETCHED)

    checkout(git_source(repo))  # what `skill-bridge fetch` does

    assert diagnose(locations).findings == []


def test_a_skill_removed_upstream_is_still_stale(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    copy = target / "code-review"
    shutil.rmtree(repo / "skills" / "code-review")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "drop the skill")

    checkout(git_source(repo), refresh=True)

    assert pending_fetch(copy) is None  # the checkout is there, the skill is not
    assert source_disappeared(copy) is not None


def test_a_copy_waiting_for_its_repository_does_not_feed_a_sync(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    lose_the_checkout(tmp_path, repo)

    entries = collect_source_skills(
        [SkillLocation(format=AgentFormat.HERMES, path=target)]
    )

    assert entries == []


def test_diff_has_nothing_to_show_while_the_repository_is_unfetched(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    lose_the_checkout(tmp_path, repo)

    report = diff_profile([SkillLocation(format=AgentFormat.HERMES, path=target)])

    assert report.checked == 1
    assert (report.diffs, report.problems) == ([], [])


def test_doctor_prints_not_fetched_with_the_command_that_helps(tmp_path):
    repo = make_repo(tmp_path)
    sync_one(repo, tmp_path)
    lose_the_checkout(tmp_path, repo)

    result = CliRunner().invoke(
        main, ["doctor", "-c", str(tmp_path / "skill-bridge.yaml")]
    )

    assert result.exit_code == 0, result.output
    assert "Not fetched" in result.output
    assert "skill-bridge fetch" in result.output
    assert "Source gone" not in result.output


def test_a_copy_whose_recorded_source_resolves_is_not_called_unfetched(tmp_path):
    repo = make_repo(tmp_path)
    target = sync_one(repo, tmp_path)
    copy = target / "code-review"
    recorded = Path(read_marker(copy)["source-path"])
    lose_the_checkout(tmp_path, repo)
    # The source the marker names still resolves — a checkout copied to another
    # path, or one this machine still reads. A missing cache entry then proves
    # nothing, so this is a source that changed, not one never fetched.
    recorded.mkdir(parents=True)

    assert pending_fetch(copy) is None
    assert source_disappeared(copy) == "source directory no longer holds a SKILL.md"

    report = diagnose([SkillLocation(format=AgentFormat.HERMES, path=target)])

    assert [finding.kind for finding in report.findings] == [STALE]


# --- a refresh that fails --------------------------------------------------


def test_a_failed_refresh_can_stop_the_run_instead_of_warning(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    first = checkout(source)
    repo.rename(tmp_path / "moved-away")

    with pytest.raises(RemoteError, match="on_refresh_failure: fail"):
        checkout(source, refresh=True, on_failure="fail")

    # The last checkout is still there: the run stopped before converting it.
    assert "Read the diff." in read_skill(first)


def test_a_collected_refresh_failure_is_reported_by_the_caller(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    first = checkout(source)
    repo.rename(tmp_path / "moved-away")
    failures = []

    with warnings.catch_warnings():
        # A collected failure is the caller's to print, not also a warning.
        warnings.simplefilter("error")
        path = checkout(source, refresh=True, failures=failures)

    assert path == first
    assert len(failures) == 1
    assert "Using the checkout" in failures[0].describe()
    assert "skills-repo" in failures[0].describe()


def test_sync_json_reports_a_refresh_failure(tmp_path):
    repo = make_repo(tmp_path)
    sync_one(repo, tmp_path)
    repo.rename(tmp_path / "moved-away")

    result = CliRunner().invoke(
        main, ["sync", "-c", str(tmp_path / "skill-bridge.yaml"), "--json"]
    )

    assert result.exit_code == 0, result.output
    doc = json.loads(result.output)
    assert len(doc["refresh-failures"]) == 1
    failure = doc["refresh-failures"][0]
    assert str(repo) in failure["source"]
    assert "Could not refresh" in failure["detail"]
    assert failure["checkout"]
    assert doc["summary"]["refresh-failures"] == 1


def test_a_refresh_failure_names_the_commit_and_age_of_the_checkout(tmp_path):
    repo = make_repo(tmp_path)
    head = head_of(repo)
    source = git_source(repo, subdir="skills")
    checkout(source)
    repo.rename(tmp_path / "moved-away")
    failures = []

    checkout(source, refresh=True, failures=failures)

    described = failures[0].describe()
    assert f"commit {head[:12]}" in described
    assert "committed" in described and "ago" in described


def test_an_old_commit_is_reported_in_days(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    path = checkout(source)
    # An hour of slack: rounding the timestamp must not turn 3 days into 2.
    stamp = f"{time.time() - (3 * 86400 + 3600):.0f} +0000"
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--amend",
            "-q",
            "--no-edit",
            "--date",
            stamp,
        ],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
        env=dict(os.environ, GIT_COMMITTER_DATE=stamp),
    )
    repo.rename(tmp_path / "moved-away")
    failures = []

    checkout(source, refresh=True, failures=failures)

    assert "committed 3 days ago" in failures[0].describe()


def test_an_unknown_refresh_policy_names_the_setting(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)

    with pytest.raises(ValueError, match="on_refresh_failure"):
        checkout(source, refresh=True, on_failure="maybe")


def test_a_profile_can_make_a_failed_refresh_an_error(tmp_path):
    repo = make_repo(tmp_path)
    target = tmp_path / "target"
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(target)}],
        on_refresh_failure="fail",
    )
    profile = load_config(path).get_profile(None)
    assert profile.on_refresh_failure == "fail"

    sync_profile(profile)
    commit_change(repo, "New instructions.")
    repo.rename(tmp_path / "moved-away")

    with pytest.raises(RemoteError, match="on_refresh_failure"):
        sync_profile(profile)

    # The stale checkout was left alone instead of converted behind our back.
    assert "New instructions." not in read_skill(target)


def test_a_source_policy_round_trips_through_a_profile(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": "https://example.com/a.git",
                "on_refresh_failure": "fail",
            },
            {"format": "claude-code", "git": "https://example.com/b.git"},
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    loaded = load_config(path)
    assert loaded.profiles["default"].sources[0].on_refresh_failure == "fail"
    assert loaded.profiles["default"].sources[1].on_refresh_failure is None

    again = save_config(loaded, tmp_path / "again.yaml")
    assert "on_refresh_failure: fail" in again.read_text(encoding="utf-8")
    reloaded = load_config(again)
    assert reloaded.profiles["default"].sources[0].on_refresh_failure == "fail"


def test_a_bad_source_refresh_policy_is_rejected(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": "https://example.com/a.git",
                "on_refresh_failure": "stop",
            }
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    with pytest.raises(ValueError, match="on_refresh_failure must be one of"):
        load_config(path)


def test_a_local_source_cannot_set_a_refresh_policy(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "path": str(tmp_path / "src"),
                "on_refresh_failure": "fail",
            }
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    with pytest.raises(ValueError, match="git source"):
        load_config(path)


def test_a_source_policy_makes_its_own_refresh_failure_stop_the_run(tmp_path):
    strict_repo = make_repo(tmp_path / "strict")
    ok_repo = make_repo(tmp_path / "ok")
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": str(strict_repo),
                "path": "skills",
                "on_refresh_failure": "fail",
            },
            {"format": "claude-code", "git": str(ok_repo), "path": "skills"},
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )
    profile = load_config(path).get_profile(None)
    sync_profile(profile)
    strict_repo.rename(tmp_path / "moved-away")

    with pytest.raises(RemoteError, match="on_refresh_failure: fail"):
        sync_profile(profile)


def test_a_sources_warn_policy_overrides_a_strict_profile(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": str(repo),
                "path": "skills",
                "on_refresh_failure": "warn",
            }
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        on_refresh_failure="fail",
    )
    profile = load_config(path).get_profile(None)
    sync_profile(profile)
    repo.rename(tmp_path / "moved-away")
    failures = []

    results = sync_profile(profile, failures=failures)

    assert failures and "Using the checkout" in failures[0].describe()
    assert results


def test_the_cli_refresh_policy_overrides_a_sources_own_policy(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": str(repo),
                "path": "skills",
                "on_refresh_failure": "fail",
            }
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        watch=False,
    )
    sync_profile(load_config(path).get_profile(None))
    repo.rename(tmp_path / "moved-away")

    result = CliRunner().invoke(
        main, ["sync", "-c", str(path), "--refresh-failure", "warn"]
    )

    printed = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "Could not refresh" in printed


def test_fetch_respects_a_sources_own_refresh_policy(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": str(repo),
                "path": "skills",
                "on_refresh_failure": "fail",
            }
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )
    sync_profile(load_config(path).get_profile(None))
    repo.rename(tmp_path / "moved-away")

    result = CliRunner().invoke(main, ["fetch", "-c", str(path), "--refresh"])

    assert result.exit_code == 1, result.output
    assert "Could not refresh" in result.output


def test_the_refresh_policy_round_trips_through_a_profile(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": "https://example.com/s.git"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        on_refresh_failure="fail",
    )

    loaded = load_config(path)
    assert loaded.profiles["default"].on_refresh_failure == "fail"

    again = save_config(loaded, tmp_path / "again.yaml")
    assert "on_refresh_failure: fail" in again.read_text(encoding="utf-8")


def test_the_default_refresh_policy_is_not_written_out(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": "https://example.com/s.git"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    loaded = load_config(path)
    assert loaded.profiles["default"].on_refresh_failure == "warn"

    again = save_config(loaded, tmp_path / "again.yaml")
    assert "on_refresh_failure" not in again.read_text(encoding="utf-8")


def test_re_running_install_keeps_the_refresh_policy(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": "https://example.com/s.git"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        name="auto-import",
        on_refresh_failure="fail",
    )

    updated = update_auto_import_config(
        load_config(path), AgentFormat.HERMES, project=tmp_path
    )

    # `install` rewrites this profile; strictness is the user's choice, not a
    # default for it to reset.
    assert updated.profiles["auto-import"].on_refresh_failure == "fail"
    again = save_config(updated, tmp_path / "again.yaml")
    assert "on_refresh_failure: fail" in again.read_text(encoding="utf-8")


def test_an_unknown_refresh_policy_in_a_profile_is_rejected(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": "https://example.com/s.git"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        on_refresh_failure="stop",
    )

    with pytest.raises(ValueError, match="on_refresh_failure"):
        load_config(path)


def test_the_sync_command_says_when_it_used_an_old_checkout(tmp_path):
    repo = make_repo(tmp_path)
    sync_one(repo, tmp_path)
    repo.rename(tmp_path / "moved-away")

    result = CliRunner().invoke(
        main, ["sync", "-c", str(tmp_path / "skill-bridge.yaml")]
    )

    assert result.exit_code == 0, result.output
    # Rich wraps the line at the console width; the sentence itself is intact.
    printed = " ".join(result.output.split())
    assert "Could not refresh" in printed
    assert "Using the checkout" in printed


def test_the_sync_command_can_fail_on_a_stale_checkout(tmp_path):
    repo = make_repo(tmp_path)
    sync_one(repo, tmp_path)
    repo.rename(tmp_path / "moved-away")

    result = CliRunner().invoke(
        main,
        [
            "sync",
            "-c",
            str(tmp_path / "skill-bridge.yaml"),
            "--refresh-failure",
            "fail",
        ],
    )

    assert result.exit_code == 1, result.output
    assert "on_refresh_failure" in result.output


def test_the_fetch_command_can_fail_on_a_stale_checkout(tmp_path):
    repo = make_repo(tmp_path)
    sync_one(repo, tmp_path)
    repo.rename(tmp_path / "moved-away")

    result = CliRunner().invoke(
        main,
        [
            "fetch",
            "-c",
            str(tmp_path / "skill-bridge.yaml"),
            "--refresh",
            "--refresh-failure",
            "fail",
        ],
    )

    assert result.exit_code == 1, result.output
    assert "Could not refresh" in result.output


# --- reading the cache without the network ---------------------------------


def test_offline_reads_the_checkout_it_already_has(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    first = checkout(source)
    repo.rename(tmp_path / "moved-away")
    failures = []

    path = checkout(source, allow_fetch=False, failures=failures)

    assert path == first
    assert failures == []  # nothing was attempted, so nothing failed
    assert "Read the diff." in read_skill(path)


def test_offline_will_not_clone_a_missing_checkout(tmp_path):
    repo = make_repo(tmp_path)

    with pytest.raises(RemoteError, match="--offline") as caught:
        checkout(git_source(repo, subdir="skills"), allow_fetch=False)

    assert "skill-bridge fetch" in str(caught.value)
    assert not checkout_dir(git_source(repo, subdir="skills")).exists()


def test_offline_cannot_also_ask_for_a_refresh(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)

    with pytest.raises(ValueError, match="--offline"):
        checkout(source, refresh=True, allow_fetch=False)


def test_sync_offline_uses_the_cache_and_does_not_fetch(tmp_path):
    repo = make_repo(tmp_path)
    sync_one(repo, tmp_path)
    repo.rename(tmp_path / "moved-away")

    result = CliRunner().invoke(
        main, ["sync", "-c", str(tmp_path / "skill-bridge.yaml"), "--offline"]
    )

    printed = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "Could not refresh" not in printed
    assert "Synced 1 conversion(s)" in printed


def test_sync_offline_names_the_checkout_that_is_missing(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    result = CliRunner().invoke(main, ["sync", "-c", str(path), "--offline"])

    printed = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "--offline" in printed
    assert "skill-bridge fetch" in printed


def test_fetch_offline_reports_a_checkout_it_did_not_fetch(tmp_path):
    repo = make_repo(tmp_path)
    sync_one(repo, tmp_path)
    repo.rename(tmp_path / "moved-away")

    result = CliRunner().invoke(
        main, ["fetch", "-c", str(tmp_path / "skill-bridge.yaml"), "--offline"]
    )

    assert result.exit_code == 0, result.output
    assert "git source(s) ready" in result.output
    assert "Could not refresh" not in result.output


def test_watch_offline_refuses_to_clone_a_missing_checkout(tmp_path):
    repo = make_repo(tmp_path)
    profile = SyncProfile(
        name="default",
        source=SkillLocation.from_dict(
            {"format": "claude-code", "git": str(repo), "path": "skills"}
        ),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=tmp_path / "out")],
    )

    with pytest.raises(RemoteError, match="--offline") as caught:
        watch_roots(profile, allow_fetch=False)

    assert "skill-bridge fetch" in str(caught.value)
    assert not checkout_dir(git_source(repo, subdir="skills")).exists()


def test_watch_offline_syncs_from_the_checkout_it_already_has(tmp_path):
    repo = make_repo(tmp_path)
    source = GitSource.parse(str(repo), subdir="skills")
    checkout(source)
    profile = SyncProfile(
        name="default",
        source=SkillLocation(
            format=AgentFormat.CLAUDE_CODE, path=Path("/nowhere"), git=source
        ),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=tmp_path / "out")],
    )
    repo.rename(tmp_path / "moved-away")
    handler = SkillWatchHandler(profile, debounce_seconds=0.0, allow_fetch=False)

    handler.trigger("change", force=True)

    assert handler.last_error is None
    assert (tmp_path / "out" / "code-review" / "SKILL.md").is_file()


def test_watch_cli_says_it_clones_a_missing_checkout(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        watch=True,
    )
    monkeypatch.setattr("skill_bridge.cli.watch_from_config", lambda **kwargs: None)

    result = CliRunner().invoke(main, ["watch", "-c", str(path)])

    printed = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "Cloning" in printed
    assert "skills-repo" in printed
    assert checkout_dir(git_source(repo, subdir="skills")).is_dir()


def test_watch_cli_offline_reports_a_missing_checkout(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        watch=True,
    )

    result = CliRunner().invoke(main, ["watch", "-c", str(path), "--offline"])

    printed = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "--offline" in printed
    assert "skill-bridge fetch" in printed
    assert not checkout_dir(git_source(repo, subdir="skills")).exists()


def test_watch_cli_offline_reads_the_checkout_it_already_has(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)
    repo.rename(tmp_path / "moved-away")
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        watch=True,
    )
    seen: dict = {}

    def fake(**kwargs):
        seen.update(kwargs)

    monkeypatch.setattr("skill_bridge.cli.watch_from_config", fake)

    result = CliRunner().invoke(main, ["watch", "-c", str(path), "--offline"])

    printed = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "Using checkout" in printed
    assert "Cloning" not in printed
    assert seen["allow_fetch"] is False


def test_fetch_offline_refuses_a_refresh(tmp_path):
    repo = make_repo(tmp_path)
    sync_one(repo, tmp_path)

    result = CliRunner().invoke(
        main,
        [
            "fetch",
            "-c",
            str(tmp_path / "skill-bridge.yaml"),
            "--offline",
            "--refresh",
        ],
    )

    assert result.exit_code == 2, result.output
    assert "--offline" in result.output


def test_a_bad_refresh_policy_is_one_line_and_not_a_traceback(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": "https://example.com/s.git"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        on_refresh_failure="stop",
    )

    for command in ("sync", "fetch", "doctor", "diff", "accept", "annotate"):
        result = CliRunner().invoke(main, [command, "-c", str(path)])
        assert result.exit_code == 1, (command, result.output)
        assert "on_refresh_failure must be one of" in result.output, command
        assert "Traceback" not in result.output, command


def test_watch_explains_a_repository_it_cannot_check_out(tmp_path):
    path = write_profile(
        tmp_path,
        sources=[
            {
                "format": "claude-code",
                "git": str(tmp_path / "missing.git"),
                "path": "skills",
            }
        ],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    result = CliRunner().invoke(main, ["watch", "-c", str(path)])

    assert result.exit_code == 1, result.output
    assert "git clone failed" in result.output
    assert "Traceback" not in result.output


# --- fetching git sources on a watch timer ---------------------------------


def git_watch_profile(tmp_path: Path, repo: Path) -> tuple[SyncProfile, Path]:
    """A profile watching ``repo`` through a checkout in the cache."""
    source = git_source(repo, subdir="skills")
    out = tmp_path / "out"
    profile = SyncProfile(
        name="default",
        source=SkillLocation(
            format=AgentFormat.CLAUDE_CODE, path=Path("/nowhere"), git=source
        ),
        targets=[SkillLocation(format=AgentFormat.HERMES, path=out)],
    )
    return profile, out


class _FakeObserver:
    def __init__(self) -> None:
        self.scheduled: list[str] = []
        self.stopped = False
        self.joined = False

    def schedule(self, handler, path, recursive=False):
        self.scheduled.append(path)
        return path

    def unschedule(self, watch) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True

    def join(self) -> None:
        self.joined = True

    def is_alive(self) -> bool:
        return True


class _FakeEventHandler:
    pass


def test_watch_sync_reads_the_checkout_without_fetching_by_default(tmp_path):
    """The default watch stays offline: a new commit is not fetched."""
    repo = make_repo(tmp_path)
    checkout(git_source(repo, subdir="skills"))
    commit_change(repo, "Upstream work that watch must not fetch.")
    profile, out = git_watch_profile(tmp_path, repo)

    handler = SkillWatchHandler(profile, debounce_seconds=0.0)
    handler.trigger("change", force=True)

    assert handler.last_error is None
    synced = (out / "code-review" / "SKILL.md").read_text(encoding="utf-8")
    assert "Read the diff." in synced
    assert "Upstream work that watch must not fetch." not in synced


def test_fetch_git_updates_reports_only_sources_whose_commit_moved(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)
    profile, _out = git_watch_profile(tmp_path, repo)

    assert watch.fetch_git_updates(profile) == []

    before = remote.checkout_commit(source)
    commit_change(repo, "Fresh upstream work.")
    updates = watch.fetch_git_updates(profile)

    after = remote.checkout_commit(source)
    assert before is not None and after is not None and after != before
    assert len(updates) == 1
    assert updates[0].before == before
    assert updates[0].after == after
    assert "moved to" in updates[0].describe()


def test_fetch_git_updates_reports_a_failure_and_keeps_the_checkout(tmp_path):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    path = checkout(source)
    repo.rename(tmp_path / "moved-away")
    profile, _out = git_watch_profile(tmp_path, repo)
    errors: list[Exception] = []

    updates = watch.fetch_git_updates(profile, on_error=errors.append)

    assert updates == []
    assert errors and "Could not refresh" in str(errors[0])
    assert "Read the diff." in read_skill(path)


def test_watch_profile_fetches_on_the_timer_and_syncs_a_new_commit(
    tmp_path, monkeypatch
):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)
    commit_change(repo, "Work landed after the watch started.")
    profile, out = git_watch_profile(tmp_path, repo)
    observer = _FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (_FakeEventHandler, lambda: observer)
    )
    clock = [0.0]
    ticks: list[int] = []

    def sleep(_seconds):
        ticks.append(1)
        if len(ticks) == 1:
            clock[0] += 60.0
        else:
            raise KeyboardInterrupt

    # Replace only the watch module's clock. subprocess waits for git with the
    # real time module, so a child cannot consume a fake watch tick.
    monkeypatch.setattr(
        watch,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep),
    )
    reasons: list[str] = []

    watch.watch_profile(
        profile,
        on_sync=lambda reason, results: reasons.append(reason),
        fetch_interval=30.0,
    )

    assert observer.stopped and observer.joined
    assert any("new commit" in reason and "moved to" in reason for reason in reasons)
    synced = (out / "code-review" / "SKILL.md").read_text(encoding="utf-8")
    assert "Work landed after the watch started." in synced


def test_watch_profile_keeps_running_when_a_timer_fetch_fails(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")
    checkout(source)
    repo.rename(tmp_path / "moved-away")
    profile, _out = git_watch_profile(tmp_path, repo)
    observer = _FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (_FakeEventHandler, lambda: observer)
    )
    clock = [0.0]
    ticks: list[int] = []

    def sleep(_seconds):
        ticks.append(1)
        if len(ticks) == 1:
            clock[0] += 60.0
        else:
            raise KeyboardInterrupt

    # Replace only the watch module's clock. subprocess waits for git with the
    # real time module, so a child cannot consume a fake watch tick.
    monkeypatch.setattr(
        watch,
        "time",
        SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep),
    )
    errors: list[Exception] = []

    watch.watch_profile(profile, on_fetch_error=errors.append, fetch_interval=30.0)

    assert observer.stopped and observer.joined
    assert errors and "Could not refresh" in str(errors[0])


def test_watch_cli_fetch_interval_passes_the_timer(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    checkout(git_source(repo, subdir="skills"))
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        watch=True,
    )
    seen: dict = {}
    monkeypatch.setattr(
        "skill_bridge.cli.watch_from_config", lambda **kwargs: seen.update(kwargs)
    )

    result = CliRunner().invoke(
        main, ["watch", "-c", str(path), "--fetch-interval", "30"]
    )

    printed = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert seen["fetch_interval"] == 30.0
    assert "Git fetch: every 30s" in printed
    assert "fetching every 30s" in printed
    assert "watch does not fetch" not in printed


def test_watch_cli_rejects_a_fetch_interval_with_offline(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        watch=True,
    )

    result = CliRunner().invoke(
        main,
        ["watch", "-c", str(path), "--offline", "--fetch-interval", "30"],
    )

    assert result.exit_code == 2, result.output
    assert "not both" in result.output


def test_watch_cli_rejects_a_non_positive_fetch_interval(tmp_path):
    repo = make_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo), "path": "skills"}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
        watch=True,
    )

    result = CliRunner().invoke(
        main, ["watch", "-c", str(path), "--fetch-interval", "0"]
    )

    assert result.exit_code == 2, result.output
    assert "greater than 0" in result.output


# --- skills kept in a submodule --------------------------------------------


def make_submodule_repo(root: Path) -> Path:
    """A skills repository whose skill lives in a submodule at vendor/lib."""
    lib = root / "skill-lib"
    skill = lib / "skills" / "code-review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        SKILL.format(body="Read the diff."), encoding="utf-8"
    )
    git(lib, "init", "-q", "-b", "main")
    git(lib, "add", "-A")
    git(lib, "commit", "-q", "-m", "add code-review")

    repo = root / "skills-repo"
    repo.mkdir()
    (repo / "README.md").write_text("# skills\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "root")
    subprocess.run(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "submodule",
            "add",
            "-q",
            str(lib),
            "vendor/lib",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    git(repo, "commit", "-q", "-m", "add the lib submodule")
    return repo


def commit_submodule_change(root: Path, body: str) -> None:
    """Move the lib submodule to a new commit and record it in the superproject."""
    lib = root / "skill-lib"
    (lib / "skills" / "code-review" / "SKILL.md").write_text(
        SKILL.format(body=body), encoding="utf-8"
    )
    git(lib, "add", "-A")
    git(lib, "commit", "-q", "-m", "rewrite the skill")
    repo = root / "skills-repo"
    sub = repo / "vendor" / "lib"
    git(sub, "fetch", "-q")
    git(sub, "checkout", "-q", "FETCH_HEAD")
    git(repo, "add", "vendor/lib")
    git(repo, "commit", "-q", "-m", "move the submodule")


def test_a_clone_initialises_submodules(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    repo = make_submodule_repo(tmp_path)

    path = checkout(git_source(repo))

    skill = path / "vendor" / "lib" / "skills" / "code-review" / "SKILL.md"
    assert skill.is_file()
    assert "Read the diff." in skill.read_text(encoding="utf-8")


def test_sync_converts_a_skill_that_lives_in_a_submodule(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    repo = make_submodule_repo(tmp_path)
    path = write_profile(
        tmp_path,
        sources=[{"format": "claude-code", "git": str(repo)}],
        targets=[{"format": "hermes", "path": str(tmp_path / "out")}],
    )

    result = CliRunner().invoke(main, ["sync", "-c", str(path)])

    printed = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "Synced 1 conversion(s)" in printed
    assert (tmp_path / "out" / "code-review" / "SKILL.md").is_file()


def test_a_refresh_moves_a_submodule_to_the_commit_the_repository_records(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    repo = make_submodule_repo(tmp_path)
    source = git_source(repo)
    checkout(source)
    commit_submodule_change(tmp_path, "Only on main.")

    path = checkout(source, refresh=True)

    skill = path / "vendor" / "lib" / "skills" / "code-review" / "SKILL.md"
    assert "Only on main." in skill.read_text(encoding="utf-8")


def test_a_checkout_with_an_empty_submodule_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    repo = make_submodule_repo(tmp_path)
    source = git_source(repo)
    path = checkout(source)
    # What a clone without submodule support leaves behind: the folder is
    # there, empty, with no repository of its own.
    shutil.rmtree(path / "vendor" / "lib")
    (path / "vendor" / "lib").mkdir()

    with pytest.raises(RemoteError, match="uninitialised submodules") as caught:
        checkout(source, allow_fetch=False)

    assert "vendor/lib" in str(caught.value)
    assert "skill-bridge fetch --refresh" in str(caught.value)


def test_a_failed_submodule_update_keeps_the_last_checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    repo = make_submodule_repo(tmp_path)
    source = git_source(repo)
    path = checkout(source)
    before = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    commit_submodule_change(tmp_path, "Only on main.")
    real_update = remote._update_submodules
    calls: list[Path] = []

    def flaky_update(repo_dir, git):
        calls.append(repo_dir)
        if len(calls) == 1:
            raise RemoteError("git submodule failed: unreachable")
        return real_update(repo_dir, git)

    monkeypatch.setattr(remote, "_update_submodules", flaky_update)
    failures = []

    path = checkout(source, refresh=True, failures=failures)

    assert len(calls) == 2  # the update failed, then the rollback put it back
    assert len(failures) == 1
    assert "git submodule failed" in str(failures[0].error)
    after = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert after == before
    skill = path / "vendor" / "lib" / "skills" / "code-review" / "SKILL.md"
    assert "Read the diff." in skill.read_text(encoding="utf-8")


def test_a_copy_keeps_its_origin_when_the_cache_root_is_a_symlink(
    tmp_path, monkeypatch
):
    real_cache = tmp_path / "real-cache"
    real_cache.mkdir()
    link = tmp_path / "cache-link"
    try:
        link.symlink_to(real_cache)
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")
    monkeypatch.setenv(CACHE_ENV, str(link))
    repo = make_repo(tmp_path)

    target = sync_one(repo, tmp_path)

    origin = read_marker(target / "code-review")["source-git"]
    assert origin["path"] == "skills/code-review"
    assert origin["url"] == str(repo)


def test_checkout_and_inside_return_resolved_paths_through_a_symlinked_cache(
    tmp_path, monkeypatch
):
    real_cache = tmp_path / "real-cache"
    real_cache.mkdir()
    link = tmp_path / "cache-link"
    try:
        link.symlink_to(real_cache)
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")
    monkeypatch.setenv(CACHE_ENV, str(link))
    repo = make_repo(tmp_path)
    source = git_source(repo, subdir="skills")

    path = checkout(source)

    root = checkout_dir(source).resolve()
    assert root.is_relative_to(real_cache)
    assert path == (root / "skills").resolve()
    assert remote._inside(source, checkout_dir(source)) == (root / "skills").resolve()

    whole = checkout(git_source(repo))

    assert whole == root
    assert remote._inside(git_source(repo), checkout_dir(git_source(repo))) == root

    target = sync_one(repo, tmp_path)
    config = load_config(tmp_path / "skill-bridge.yaml")
    assert watch_roots(config.get_profile(None)) == [(root / "skills").resolve()]

    repo.rename(tmp_path / "moved-away")
    failures = []
    checkout(source, refresh=True, failures=failures)
    assert failures[0].path == root

    copy = target / "code-review"
    lose_the_checkout(tmp_path, repo)
    assert pending_fetch(copy) == root


def test_a_local_permission_error_does_not_get_the_credentials_hint(monkeypatch):
    def denied(*args, **kwargs):
        return subprocess.CompletedProcess(
            args[0],
            128,
            "",
            "fatal: cannot open '/private/skills': Permission denied\n",
        )

    monkeypatch.setattr("skill_bridge.remote.subprocess.run", denied)

    with pytest.raises(RemoteError) as caught:
        checkout(git_source("https://example.invalid/s.git"))

    message = str(caught.value)
    assert "Permission denied" in message
    assert "private repository needs credentials" not in message
