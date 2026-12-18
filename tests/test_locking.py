"""One mutating run at a time: a second sync must not interleave with the first.

The lock is held by the operating system, so these tests use a real second
process rather than a nested call: within one process a nested run is the same
run and is meant to pass straight through.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge import watch
from skill_bridge.cli import main
from skill_bridge.config import load_config
from skill_bridge.doctor import diagnose, repair
from skill_bridge.locking import LockTimeout, exclusive_run, lock_path
from skill_bridge.sync import run_prune, run_sync
from skill_bridge.trash import list_trash

SKILL = (
    "---\n"
    "name: {name}\n"
    "description: {name} for the locking tests.\n"
    "---\n\n"
    "# {name}\n\n"
    "Body paragraph.\n"
)

HOLDER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from skill_bridge.locking import exclusive_run

    with exclusive_run(Path(sys.argv[1]), wait=0):
        print("ready", flush=True)
        time.sleep(float(sys.argv[2]))
    """
)


def write_profile_config(
    path: Path,
    source: Path,
    target: Path,
    *,
    profile: str = "test",
    target_format: str = "hermes",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {
                "default_profile": profile,
                "profiles": {
                    profile: {
                        "source": {"format": "generic", "path": str(source)},
                        "targets": [{"format": target_format, "path": str(target)}],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return path


def write_project(tmp_path: Path, *names: str) -> Path:
    source = tmp_path / "src"
    for name in names or ("demo",):
        (source / name).mkdir(parents=True)
        (source / name / "SKILL.md").write_text(
            SKILL.format(name=name), encoding="utf-8"
        )
    return write_profile_config(
        tmp_path / "skill-bridge.yaml", source, tmp_path / "tgt"
    )


def shell_output(result) -> str:
    """Whatever the command wrote, whether click kept it in one stream or two."""
    text = result.output
    try:
        text += result.stderr
    except (AttributeError, ValueError):  # older/newer click differences
        pass
    return text


def hold_lock(path: Path, seconds: float = 60.0) -> subprocess.Popen:
    """A separate process that holds ``path`` until it is told to stop."""
    process = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(path), str(seconds)],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready"
    return process


def stop(process: subprocess.Popen, *, kill: bool = False) -> None:
    (process.kill if kill else process.terminate)()
    process.wait(timeout=30)
    if process.stdout is not None:
        process.stdout.close()


def test_the_lock_sits_beside_the_config(tmp_path):
    assert (
        lock_path(tmp_path / "skill-bridge.yaml")
        == (tmp_path / ".skill-bridge.lock").resolve()
    )


def test_a_nested_run_passes_straight_through(tmp_path):
    """doctor --fix prunes and then syncs while holding one lock."""
    path = tmp_path / ".skill-bridge.lock"

    with exclusive_run(path, wait=0), exclusive_run(path, wait=0):
        acquired = True

    assert acquired


@pytest.mark.parametrize("action", ["sync", "prune", "repair"])
def test_every_mutating_run_gives_up_instead_of_sharing(tmp_path, action):
    config = write_project(tmp_path)
    holder = hold_lock(lock_path(config))
    try:
        with pytest.raises(LockTimeout) as caught:
            if action == "sync":
                run_sync(config_path=config, lock_wait=0)
            elif action == "prune":
                run_prune(config_path=config, lock_wait=0)
            else:
                report = diagnose(load_config(config).get_profile("test").targets)
                repair(report, config_path=config, lock_wait=0)
    finally:
        stop(holder)

    message = str(caught.value)
    assert ".skill-bridge.lock" in message
    assert "another skill-bridge run" in message


def test_a_killed_holder_leaves_no_stale_lock(tmp_path):
    config = write_project(tmp_path)
    path = lock_path(config)
    holder = hold_lock(path, seconds=300)
    stop(holder, kill=True)

    with exclusive_run(path, wait=2):
        pass  # the operating system released it with the process


def test_repair_holds_the_lock_across_prune_and_sync(tmp_path):
    config = write_project(tmp_path, "gone", "behind")
    run_sync(config_path=config)
    (tmp_path / "src" / "gone" / "SKILL.md").unlink()
    (tmp_path / "src" / "gone").rmdir()
    behind = tmp_path / "src" / "behind" / "SKILL.md"
    behind.write_text(
        behind.read_text(encoding="utf-8") + "\n## Added later\n", encoding="utf-8"
    )
    report = diagnose(load_config(config).get_profile("test").targets)

    result = repair(report, config_path=config, lock_wait=0)

    # Both steps re-entered the lock the repair already holds, so nothing timed
    # out and the whole repair happened under one guard.
    assert (result.pruned, result.refreshed) == (1, 1)
    assert not (tmp_path / "tgt" / "gone").exists()
    assert "## Added later" in (tmp_path / "tgt" / "behind" / "SKILL.md").read_text(
        encoding="utf-8"
    )


def test_the_command_names_the_lock_instead_of_crashing(tmp_path):
    config = write_project(tmp_path)
    holder = hold_lock(lock_path(config))
    try:
        result = CliRunner().invoke(
            main, ["sync", "--config", str(config), "--lock-timeout", "0"]
        )
    finally:
        stop(holder)

    assert result.exit_code == 1
    text = shell_output(result)
    assert "another skill-bridge run" in text
    assert "Traceback" not in text


def test_doctor_fix_names_the_lock_too(tmp_path):
    config = write_project(tmp_path)
    run_sync(config_path=config)
    # A repair only takes the lock when there is something to repair.
    (tmp_path / "src" / "demo" / "SKILL.md").unlink()
    (tmp_path / "src" / "demo").rmdir()
    holder = hold_lock(lock_path(config))
    try:
        result = CliRunner().invoke(
            main,
            [
                "doctor",
                "--config",
                str(config),
                "--fix",
                "--lock-timeout",
                "0",
            ],
        )
    finally:
        stop(holder)

    assert result.exit_code == 1
    assert "another skill-bridge run" in shell_output(result)


def test_a_waiting_run_continues_once_the_lock_is_free(tmp_path):
    config = write_project(tmp_path)
    path = lock_path(config)
    holder = hold_lock(path, seconds=0.4)
    started = time.monotonic()

    results = run_sync(config_path=config, lock_wait=30)

    stop(holder)
    assert [result.skill_name for result in results] == ["demo"]
    assert time.monotonic() - started < 30
    assert (tmp_path / "tgt" / "demo" / "SKILL.md").is_file()


@pytest.mark.parametrize("action", ["restore", "undo"])
def test_restore_and_undo_take_the_profile_lock(tmp_path, action):
    """A running sync or watch blocks a restore from writing the same path."""
    config = write_project(tmp_path)
    run_sync(config_path=config)
    (tmp_path / "src" / "demo" / "SKILL.md").unlink()
    (tmp_path / "src" / "demo").rmdir()
    run_prune(config_path=config)
    entries = list_trash()
    assert len(entries) == 1
    entry = entries[0]
    assert lock_path(config) in entry.lock_paths
    args = ["restore", entry.id] if action == "restore" else ["undo"]

    holder = hold_lock(lock_path(config))
    try:
        blocked = CliRunner().invoke(main, [*args, "--lock-timeout", "0"])
    finally:
        stop(holder)

    assert blocked.exit_code == 1
    text = shell_output(blocked)
    assert "another skill-bridge run" in text
    assert ".skill-bridge.lock" in text
    assert "Traceback" not in text
    assert not (tmp_path / "tgt" / "demo").exists()
    assert [item.id for item in list_trash()] == [entry.id]

    allowed = CliRunner().invoke(main, [*args, "--lock-timeout", "0"])
    assert allowed.exit_code == 0, allowed.output
    assert (tmp_path / "tgt" / "demo" / "SKILL.md").is_file()
    assert list_trash() == []


@pytest.mark.parametrize("action", ["remove", "uninstall"])
def test_remove_and_uninstall_take_the_profile_lock(tmp_path, action, monkeypatch):
    """Restore and undo wait for remove --trash-copies and uninstall."""
    config = write_project(tmp_path)
    run_sync(config_path=config)
    target = tmp_path / "tgt"
    if action == "remove":
        monkeypatch.chdir(tmp_path)
        args = [
            "remove",
            "test",
            "--trash-copies",
            "--lock-timeout",
            "0",
        ]
        trash_action = "remove"
    else:
        args = [
            "uninstall",
            "--harness",
            "hermes",
            "--to-path",
            str(target),
            "--config",
            str(config),
            "--lock-timeout",
            "0",
        ]
        trash_action = "uninstall"

    holder = hold_lock(lock_path(config))
    try:
        blocked = CliRunner().invoke(main, args)
    finally:
        stop(holder)

    assert blocked.exit_code == 1
    text = shell_output(blocked)
    assert "another skill-bridge run" in text
    assert ".skill-bridge.lock" in text
    assert "Traceback" not in text
    assert (target / "demo" / "SKILL.md").is_file()
    assert config.is_file()
    assert list_trash() == []

    allowed = CliRunner().invoke(main, args)
    assert allowed.exit_code == 0, allowed.output
    assert not (target / "demo").exists()
    assert not config.exists()
    entries = [entry for entry in list_trash() if entry.action == trash_action]
    assert len(entries) == 1
    assert lock_path(config) in entries[0].lock_paths

    # Restore and undo of the saved copy wait for the same profile lock.
    holder = hold_lock(lock_path(config))
    try:
        blocked_restore = CliRunner().invoke(
            main, ["restore", entries[0].id, "--lock-timeout", "0"]
        )
        blocked_undo = CliRunner().invoke(main, ["undo", "--lock-timeout", "0"])
    finally:
        stop(holder)

    for blocked in (blocked_restore, blocked_undo):
        assert blocked.exit_code == 1
        text = shell_output(blocked)
        assert "another skill-bridge run" in text
        assert "Traceback" not in text
    assert not (target / "demo").exists()
    assert not config.exists()
    assert [entry.id for entry in list_trash()] == [entries[0].id]

    undone = CliRunner().invoke(main, ["undo", "--lock-timeout", "0"])
    assert undone.exit_code == 0, undone.output
    assert (target / "demo" / "SKILL.md").is_file()
    assert config.is_file()
    assert list_trash() == []


def test_uninstall_locks_the_resolved_config_without_a_matching_config(
    tmp_path, monkeypatch
):
    """Without a matching config, uninstall still takes the resolved config lock."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    source = tmp_path / "src"
    skill_dir = source / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(SKILL.format(name="demo"), encoding="utf-8")
    target = tmp_path / "tgt"
    config = project / "skill-bridge.yaml"
    write_profile_config(config, source, target)
    run_sync(config_path=config)
    # The config load_config resolves no longer names the uninstalled target.
    write_profile_config(config, source, tmp_path / "elsewhere")
    args = [
        "uninstall",
        "--harness",
        "hermes",
        "--to-path",
        str(target),
        "--lock-timeout",
        "0",
    ]

    holder = hold_lock(lock_path(config))
    try:
        blocked = CliRunner().invoke(main, args)
    finally:
        stop(holder)

    assert blocked.exit_code == 1
    assert "another skill-bridge run" in shell_output(blocked)
    assert (target / "demo" / "SKILL.md").is_file()
    assert list_trash() == []

    allowed = CliRunner().invoke(main, args)
    assert allowed.exit_code == 0, allowed.output
    assert not (target / "demo").exists()
    assert config.is_file()
    entries = list_trash()
    assert len(entries) == 1
    assert entries[0].action == "uninstall"
    assert lock_path(config) in entries[0].lock_paths


def test_uninstall_without_config_locks_the_working_directory(tmp_path, monkeypatch):
    """With no config to resolve, uninstall still takes a shared profile lock."""
    config = write_project(tmp_path)
    run_sync(config_path=config)
    target = tmp_path / "tgt"
    project = tmp_path / "project"
    project.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(project)
    args = [
        "uninstall",
        "--harness",
        "hermes",
        "--to-path",
        str(target),
        "--lock-timeout",
        "0",
    ]
    fallback_lock = lock_path(None)

    holder = hold_lock(fallback_lock)
    try:
        blocked = CliRunner().invoke(main, args)
    finally:
        stop(holder)

    assert blocked.exit_code == 1
    assert "another skill-bridge run" in shell_output(blocked)
    assert (target / "demo" / "SKILL.md").is_file()
    assert list_trash() == []

    allowed = CliRunner().invoke(main, args)
    assert allowed.exit_code == 0, allowed.output
    assert not (target / "demo").exists()
    entries = list_trash()
    assert len(entries) == 1
    assert entries[0].action == "uninstall"
    assert fallback_lock in entries[0].lock_paths


def test_uninstall_stale_only_locks_the_config_that_owns_the_target(
    tmp_path, monkeypatch
):
    """A profile in .skill-bridge gets its own lock, not the first config's."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    source = tmp_path / "src"
    skill_dir = source / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(SKILL.format(name="demo"), encoding="utf-8")
    first = write_profile_config(
        project / "skill-bridge.yaml",
        source,
        tmp_path / "other",
        profile="other",
        target_format="cursor",
    )
    target = tmp_path / "tgt"
    config = write_profile_config(
        project / ".skill-bridge" / "skill-bridge.yaml", source, target
    )
    run_sync(config_path=config)
    shutil.rmtree(skill_dir)
    args = [
        "uninstall",
        "--harness",
        "hermes",
        "--to-path",
        str(target),
        "--stale-only",
        "--lock-timeout",
        "0",
    ]

    holder = hold_lock(lock_path(config))
    try:
        blocked = CliRunner().invoke(main, args)
    finally:
        stop(holder)

    assert blocked.exit_code == 1
    assert "another skill-bridge run" in shell_output(blocked)
    assert (target / "demo" / "SKILL.md").is_file()
    assert list_trash() == []

    allowed = CliRunner().invoke(main, args)
    assert allowed.exit_code == 0, allowed.output
    assert not (target / "demo").exists()
    entries = list_trash()
    assert len(entries) == 1
    assert entries[0].action == "uninstall"
    assert lock_path(config) in entries[0].lock_paths
    assert lock_path(first) not in entries[0].lock_paths


def test_watch_sync_takes_the_profile_lock(tmp_path):
    """A watch sync waits for the lock and then runs once it is free."""
    config = write_project(tmp_path)
    profile = load_config(config).get_profile("test")
    handler = watch.SkillWatchHandler(
        profile, profile_lock=lock_path(config), lock_wait=0
    )
    errors: list[Exception] = []
    handler.on_error = errors.append

    holder = hold_lock(lock_path(config))
    try:
        handler.trigger("change", force=True)
    finally:
        stop(holder)

    assert len(errors) == 1
    assert isinstance(errors[0], LockTimeout)
    assert not (tmp_path / "tgt" / "demo").exists()

    handler.trigger("change", force=True)

    assert (tmp_path / "tgt" / "demo" / "SKILL.md").is_file()
