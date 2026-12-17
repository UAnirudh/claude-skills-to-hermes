"""Watch mode must work with the profiles `install` writes."""

import os
import shutil
import threading
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from skill_bridge import agent_paths, watch
from skill_bridge.agent_paths import global_skill_root
from skill_bridge.cli import main
from skill_bridge.config import (
    SkillLocation,
    SyncProfile,
    auto_import_config,
    load_config,
)
from skill_bridge.converter import STAGING_PREFIX
from skill_bridge.locking import lock_path
from skill_bridge.models import AgentFormat
from skill_bridge.provenance import write_marker
from skill_bridge.sync import sync_profile
from skill_bridge.trash import list_trash


def write_skill(root: Path, name: str) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {name} watched across harnesses in tests.\n"
        "---\n\n# Watched\n",
        encoding="utf-8",
    )
    return skill_dir


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(agent_paths, "user_home", lambda: fake_home)
    return fake_home


class FakeEventHandler:
    def __init__(self) -> None:
        pass


class FakeObserver:
    def __init__(self) -> None:
        self.scheduled: list[str] = []
        self.unscheduled: list[str] = []
        self.started = False
        self.stopped = False
        self.joined = False
        self.alive = True

    def schedule(self, handler, path, recursive=False):
        self.scheduled.append(path)
        return path

    def unschedule(self, watch) -> None:
        self.unscheduled.append(watch)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def join(self) -> None:
        self.joined = True

    def is_alive(self) -> bool:
        return self.alive


def interrupt_sleep(_seconds: float) -> None:
    raise KeyboardInterrupt


def test_auto_profile_watches_every_source_harness(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "a")
    write_skill(global_skill_root(AgentFormat.GEMINI), "b")

    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)
    roots = watch.watch_roots(profile)

    assert set(roots) == {
        global_skill_root(AgentFormat.CLAUDE_CODE),
        global_skill_root(AgentFormat.GEMINI),
    }
    assert global_skill_root(AgentFormat.HERMES) not in roots


def test_auto_profile_ignores_shared_target_folder(home):
    """Amp and Codex both use ~/.agents/skills: never watch our own output."""
    write_skill(global_skill_root(AgentFormat.AMP), "shared")

    profile = auto_import_config(AgentFormat.CODEX).get_profile(None)

    assert watch.watch_roots(profile) == []


def test_cline_has_its_own_folder_and_is_watched(home):
    write_skill(global_skill_root(AgentFormat.CLINE), "cline-skill")

    profile = auto_import_config(AgentFormat.CODEX).get_profile(None)

    assert watch.watch_roots(profile) == [global_skill_root(AgentFormat.CLINE)]


def test_project_scope_auto_profile_watches_project_sources(
    home, tmp_path, monkeypatch
):
    project = tmp_path / "repo"
    project.mkdir()
    monkeypatch.chdir(project)
    write_skill(project / ".cursor" / "skills", "project-skill")

    profile = auto_import_config(AgentFormat.HERMES, scope="project").get_profile(None)

    assert watch.watch_roots(profile) == [project / ".cursor" / "skills"]


def test_single_source_profile_still_works(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "x")

    profile = SyncProfile(
        name="legacy",
        source=SkillLocation(
            format=AgentFormat.CLAUDE_CODE,
            path=global_skill_root(AgentFormat.CLAUDE_CODE),
        ),
        targets=[
            SkillLocation(
                format=AgentFormat.HERMES, path=global_skill_root(AgentFormat.HERMES)
            )
        ],
    )

    assert watch.watch_roots(profile) == [global_skill_root(AgentFormat.CLAUDE_CODE)]


def test_missing_source_directories_are_skipped(home):
    write_skill(global_skill_root(AgentFormat.ROO), "present")

    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)

    assert watch.watch_roots(profile) == [global_skill_root(AgentFormat.ROO)]


def test_watch_profile_schedules_all_auto_sources(home, monkeypatch):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "one")
    write_skill(global_skill_root(AgentFormat.GEMINI), "two")
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)

    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch.time, "sleep", interrupt_sleep)

    watch.watch_profile(profile)

    assert sorted(observer.scheduled) == sorted(
        [
            str(global_skill_root(AgentFormat.CLAUDE_CODE)),
            str(global_skill_root(AgentFormat.GEMINI)),
        ]
    )
    assert observer.started and observer.stopped and observer.joined


def test_watch_survives_having_no_sources_yet(home, monkeypatch):
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)

    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch.time, "sleep", interrupt_sleep)

    watch.watch_profile(profile)

    assert observer.scheduled == []
    assert observer.stopped


def test_trigger_syncs_auto_profile(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "auto-skill")
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)

    seen = []
    handler = watch.SkillWatchHandler(
        profile, on_sync=lambda reason, results: seen.append(results)
    )
    handler.trigger("SKILL.md")

    assert [r.skill_name for r in seen[0]] == ["auto-skill"]
    assert (global_skill_root(AgentFormat.HERMES) / "auto-skill" / "SKILL.md").is_file()


def test_watch_with_merge_combines_copies_edited_in_two_harnesses(home):
    """A watched sync with merge keeps both harnesses' edits, not just one."""
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    origin = home / "origin" / "demo"
    origin.mkdir(parents=True)
    (origin / "SKILL.md").write_text(
        "---\nname: demo\ndescription: origin copy\n---\n\n# Demo\n\n"
        "First paragraph of the body.\n\n"
        "Third paragraph of the body.\n",
        encoding="utf-8",
    )
    # Both copies are generated from one source, so each records an ancestor —
    # and `install --all` writes them into the harnesses it also reads from.
    sync_profile(
        SyncProfile(
            name="origin",
            source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin.parent),
            targets=[
                SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
                SkillLocation(format=AgentFormat.HERMES, path=hermes),
            ],
        )
    )
    claude_skill = claude / "demo" / "SKILL.md"
    hermes_skill = hermes / "demo" / "SKILL.md"
    for path, old, new in (
        (
            claude_skill,
            "First paragraph of the body.",
            "First paragraph, edited in Claude Code.",
        ),
        (
            hermes_skill,
            "Third paragraph of the body.",
            "Third paragraph, edited in Hermes.",
        ),
    ):
        text = path.read_text(encoding="utf-8")
        assert old in text, old
        path.write_text(text.replace(old, new), encoding="utf-8")
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)

    handler = watch.SkillWatchHandler(profile, debounce_seconds=0.0, merge=True)
    handler.trigger("SKILL.md", changed_paths=[claude_skill])

    assert handler.last_error is None
    for path in (claude_skill, hermes_skill):
        synced = path.read_text(encoding="utf-8")
        assert "edited in Claude Code" in synced
        assert "edited in Hermes" in synced
        assert "<<<<<<<" not in synced


def test_watch_does_not_fan_out_a_copy_with_conflict_markers(home):
    """An edit to a copy somebody is still resolving must not spread it."""
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    skill = write_skill(claude, "demo")
    (skill / "SKILL.md").write_text(
        (skill / "SKILL.md").read_text(encoding="utf-8")
        + "\n<<<<<<< claude-code\nmine\n=======\ntheirs\n>>>>>>> hermes\n",
        encoding="utf-8",
    )
    # What a merge leaves behind: the copy carries markers and says so, so the
    # next sync would otherwise read it as the skill's current content.
    write_marker(
        skill,
        source_format=AgentFormat.CLAUDE_CODE,
        target_format=AgentFormat.CLAUDE_CODE,
        local_changes=True,
    )
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)

    seen = []
    handler = watch.SkillWatchHandler(
        profile,
        debounce_seconds=0.0,
        on_sync=lambda reason, results: seen.append(results),
    )
    handler.trigger("SKILL.md", changed_paths=[skill / "SKILL.md"])

    assert handler.last_error is None
    assert not (hermes / "demo").exists()
    notes = [warning for result in seen[0] for warning in result.warnings]
    assert any("conflict markers" in note for note in notes), notes


def test_watch_cli_reports_a_refused_copy_as_skipped(tmp_path, home, monkeypatch):
    """The watch command must not print OK for a target it never wrote."""
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    skill = write_skill(claude, "demo")
    (skill / "SKILL.md").write_text(
        (skill / "SKILL.md").read_text(encoding="utf-8")
        + "\n<<<<<<< claude-code\nmine\n=======\ntheirs\n>>>>>>> hermes\n",
        encoding="utf-8",
    )
    write_marker(
        skill,
        source_format=AgentFormat.CLAUDE_CODE,
        target_format=AgentFormat.CLAUDE_CODE,
        local_changes=True,
    )
    config = tmp_path / "skill-bridge.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "default_profile": "test",
                "profiles": {
                    "test": {
                        "sources": [{"format": "claude-code", "path": str(claude)}],
                        "targets": [
                            {
                                "format": "hermes",
                                "path": str(global_skill_root(AgentFormat.HERMES)),
                            }
                        ],
                        "watch": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    def fake_watch(**kwargs):
        """Run the one sync the watch would have run, through its callback."""
        profile = load_config(kwargs["config_path"]).get_profile(kwargs["profile_name"])
        kwargs["on_sync"]("SKILL.md", sync_profile(profile))

    monkeypatch.setattr("skill_bridge.cli.watch_from_config", fake_watch)

    result = CliRunner().invoke(main, ["watch", "--config", str(config)])

    assert result.exit_code == 0, result.output
    assert "demo -> hermes (skipped)" in result.output
    assert "OK demo" not in result.output
    assert "conflict markers" in result.output


def test_watch_merges_a_copy_written_by_a_merge(home, monkeypatch):
    """A resolved copy is combined with the other harnesses, not fanned out."""
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    skill = write_skill(claude, "demo")
    # What a merge leaves behind, and what resolving one keeps: the copy says a
    # merge wrote it, so the next change to it must not overwrite anybody.
    write_marker(
        skill,
        source_format=AgentFormat.CLAUDE_CODE,
        target_format=AgentFormat.CLAUDE_CODE,
        local_changes=True,
    )
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)
    calls: list[dict] = []

    def fake_sync(_profile, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(watch, "sync_profile", fake_sync)
    handler = watch.SkillWatchHandler(profile, debounce_seconds=0.0)
    handler.trigger("SKILL.md", changed_paths=[skill / "SKILL.md"])

    assert calls and calls[0].get("merge") is True
    assert calls[0].get("skill_name") == "demo"
    # Nobody asked for that merge, so the sync has to report what it combined.
    assert calls[0].get("implicit_merge") is True


def test_watch_says_when_it_combines_a_merge_written_copy(home):
    """A watch sync nobody asked to merge must say it combined copies."""
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    origin = home / "origin" / "demo"
    origin.mkdir(parents=True)
    (origin / "SKILL.md").write_text(
        "---\nname: demo\ndescription: origin copy\n---\n\n# Demo\n\n"
        "First paragraph of the body.\n\n"
        "Second paragraph of the body.\n\n"
        "Third paragraph of the body.\n",
        encoding="utf-8",
    )
    sync_profile(
        SyncProfile(
            name="origin",
            source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin.parent),
            targets=[
                SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
                SkillLocation(format=AgentFormat.HERMES, path=hermes),
            ],
        )
    )
    claude_skill = claude / "demo" / "SKILL.md"
    hermes_skill = hermes / "demo" / "SKILL.md"
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)

    def edit(path: Path, old: str, new: str) -> None:
        text = path.read_text(encoding="utf-8")
        assert old in text, old
        path.write_text(text.replace(old, new), encoding="utf-8")

    # A merge with nothing to resolve, so both copies say a merge wrote them.
    edit(
        claude_skill, "First paragraph of the body.", "First paragraph, in Claude Code."
    )
    edit(hermes_skill, "Third paragraph of the body.", "Third paragraph, in Hermes.")
    watch.SkillWatchHandler(profile, debounce_seconds=0.0, merge=True).trigger(
        "SKILL.md", changed_paths=[claude_skill]
    )
    # Both harnesses edit again: the next change has two copies to combine.
    edit(
        claude_skill,
        "Second paragraph of the body.",
        "Second paragraph, later in Claude Code.",
    )
    edit(
        hermes_skill, "description: origin copy", "description: hermes after the merge"
    )

    seen = []
    handler = watch.SkillWatchHandler(
        profile,
        debounce_seconds=0.0,
        on_sync=lambda reason, results: seen.append(results),
    )
    handler.trigger("SKILL.md", changed_paths=[claude_skill])

    assert handler.last_error is None
    notes = [warning for result in seen[0] for warning in result.warnings]
    assert any("without --merge" in note for note in notes), notes
    for path in (claude_skill, hermes_skill):
        synced = path.read_text(encoding="utf-8")
        assert "Second paragraph, later in Claude Code." in synced
        assert "hermes after the merge" in synced


def test_watch_says_when_a_plain_sync_leaves_an_edit_behind(home):
    """A watch sync must not choose between two edited copies in silence."""
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    origin = home / "origin" / "demo"
    origin.mkdir(parents=True)
    (origin / "SKILL.md").write_text(
        "---\nname: demo\ndescription: origin copy\n---\n\n# Demo\n\n"
        "First paragraph of the body.\n\n"
        "Second paragraph of the body.\n\n"
        "Third paragraph of the body.\n",
        encoding="utf-8",
    )
    sync_profile(
        SyncProfile(
            name="origin",
            source=SkillLocation(format=AgentFormat.CLAUDE_CODE, path=origin.parent),
            targets=[
                SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
                SkillLocation(format=AgentFormat.HERMES, path=hermes),
            ],
        )
    )
    claude_skill = claude / "demo" / "SKILL.md"
    hermes_skill = hermes / "demo" / "SKILL.md"
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)

    def edit(path: Path, old: str, new: str) -> None:
        text = path.read_text(encoding="utf-8")
        assert old in text, old
        path.write_text(text.replace(old, new), encoding="utf-8")
        # File times come from a coarse clock on Windows, so an edit written
        # right after the sync that wrote the copy can carry its timestamp and
        # not look newer. A person edits a moment later, so say so here too.
        later = path.stat().st_mtime_ns + 1_000_000_000
        os.utime(path, ns=(later, later))

    edit(
        claude_skill,
        "First paragraph of the body.",
        "First paragraph, in Claude Code.",
    )
    edit(hermes_skill, "Third paragraph of the body.", "Third paragraph, in Hermes.")

    seen = []
    handler = watch.SkillWatchHandler(
        profile,
        debounce_seconds=0.0,
        on_sync=lambda reason, results: seen.append(results),
    )
    handler.trigger("SKILL.md", changed_paths=[claude_skill])

    assert handler.last_error is None
    notes = [warning for result in seen[0] for warning in result.warnings]
    assert any("synced the claude-code copy" in note for note in notes), notes
    assert any("edits in hermes were not combined" in note for note in notes), notes
    # Nobody asked for a merge, so this is a warning, not a merge report.
    assert not any("without --merge" in note for note in notes), notes


def test_trigger_reports_errors_without_dying(home):
    profile = auto_import_config(AgentFormat.HERMES).get_profile(
        None
    )  # no sources at all

    errors = []
    handler = watch.SkillWatchHandler(profile, on_error=errors.append)
    handler.trigger("SKILL.md")

    assert errors and isinstance(errors[0], FileNotFoundError)
    assert isinstance(handler.last_error, FileNotFoundError)


def test_an_event_during_a_sync_waits_for_it_instead_of_racing_it(home, monkeypatch):
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)
    started = threading.Event()
    release = threading.Event()
    runs: list[str] = []

    def slow_sync(_profile, **kwargs):
        runs.append("run")
        started.set()
        release.wait(5)
        return []

    monkeypatch.setattr(watch, "sync_profile", slow_sync)
    handler = watch.SkillWatchHandler(profile, debounce_seconds=0.0)

    worker = threading.Thread(target=handler.trigger, args=("first",))
    worker.start()
    assert started.wait(5)
    handler.trigger("second")  # arrives while the first sync is still running
    release.set()
    worker.join(5)

    assert len(runs) == 1  # never two syncs at once
    handler.flush_pending()
    assert len(runs) == 2  # and the event was not lost


def test_a_callback_that_raises_does_not_stop_the_watcher(home):
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "watched")
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)

    def closed_pipe(reason, results):
        raise BrokenPipeError("stdout closed")

    handler = watch.SkillWatchHandler(
        profile, debounce_seconds=0.0, on_sync=closed_pipe
    )
    handler.trigger("first")

    assert isinstance(handler.last_error, BrokenPipeError)

    seen = []
    handler.on_sync = lambda reason, results: seen.append(results)
    handler.trigger("second", force=True)

    assert [result.skill_name for result in seen[0]] == ["watched"]
    assert handler.last_error is None


def test_a_dead_observer_stops_the_loop_instead_of_watching_nothing(home, monkeypatch):
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)
    observer = FakeObserver()
    observer.alive = False
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)

    with pytest.raises(RuntimeError, match="observer"):
        watch.watch_profile(profile)

    assert observer.stopped and observer.joined


def test_a_deleted_root_is_forgotten_so_it_can_be_watched_again(home):
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    write_skill(claude, "one")
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)
    observer = FakeObserver()
    roots = watch._RootWatcher(observer, object(), profile)
    assert roots.refresh() == [claude]

    shutil.rmtree(claude)
    roots.forget(str(claude))  # watchdog reports the root's own deletion
    assert observer.unscheduled == [str(claude)]

    # Recreated before the rescan that would have noticed it missing: the
    # forgotten watch is what lets it be armed again.
    write_skill(claude, "back")
    assert roots.refresh() == [claude]
    assert observer.scheduled == [str(claude), str(claude)]


def test_a_source_root_that_is_recreated_is_watched_again(home, monkeypatch):
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    write_skill(claude, "one")
    profile = auto_import_config(AgentFormat.HERMES).get_profile(None)

    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch, "RESCAN_SECONDS", 0.0)
    ticks: list[int] = []

    def sleep(_seconds):
        ticks.append(1)
        if len(ticks) == 1:
            shutil.rmtree(claude)  # a harness directory is deleted ...
        elif len(ticks) == 2:
            write_skill(claude, "back")  # ... and created again
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(watch.time, "sleep", sleep)

    watch.watch_profile(profile)

    assert observer.scheduled == [str(claude), str(claude)]
    assert observer.unscheduled == [os.path.realpath(claude)]


class FakeEvent:
    def __init__(self, event_type, src_path, is_directory=False, dest_path=""):
        self.event_type = event_type
        self.src_path = src_path
        self.is_directory = is_directory
        self.dest_path = dest_path


def test_reading_a_source_file_is_not_a_change():
    """Syncing reads SKILL.md; a read event must not re-trigger the sync."""
    path = "/home/.claude/skills/demo/SKILL.md"

    assert not watch.is_relevant_event(FakeEvent("opened", path))
    assert not watch.is_relevant_event(FakeEvent("closed_no_write", path))
    assert not watch.is_relevant_event(FakeEvent("closed", path))


def test_write_events_are_changes():
    skill_md = "/home/.claude/skills/demo/SKILL.md"

    assert watch.is_relevant_event(FakeEvent("modified", skill_md))
    assert watch.is_relevant_event(FakeEvent("created", skill_md))
    assert watch.is_relevant_event(FakeEvent("deleted", skill_md))
    assert watch.is_relevant_event(
        FakeEvent("modified", "/home/.claude/skills/demo/references/guide.md")
    )


def test_unrelated_files_and_directories_are_ignored():
    assert not watch.is_relevant_event(
        FakeEvent("modified", "/home/.claude/skills/demo/notes.txt")
    )
    assert not watch.is_relevant_event(
        FakeEvent("created", "/home/.claude/skills/demo", is_directory=True)
    )


def test_watch_from_config_with_install_written_config(home, tmp_path, monkeypatch):
    write_skill(global_skill_root(AgentFormat.COPILOT), "from-copilot")
    config_path = tmp_path / "skill-bridge.yaml"
    config_path.write_text(
        "default_profile: auto-import\n"
        "profiles:\n"
        "  auto-import:\n"
        "    sources: auto\n"
        "    targets:\n"
        "      - format: hermes\n"
        f"        path: {global_skill_root(AgentFormat.HERMES)}\n"
        "    watch: true\n",
        encoding="utf-8",
    )

    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch.time, "sleep", interrupt_sleep)

    watch.watch_from_config(config_path=config_path)

    assert observer.scheduled == [str(global_skill_root(AgentFormat.COPILOT))]


def _write_config(config_path: Path, *targets: AgentFormat) -> None:
    lines = [
        "default_profile: auto-import",
        "profiles:",
        "  auto-import:",
        "    sources: auto",
        "    targets:",
    ]
    for fmt in targets:
        lines.append(f"      - format: {fmt.value}")
        lines.append(f"        path: {global_skill_root(fmt)}")
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_a_config_edit_reaches_a_running_watch(home, tmp_path, monkeypatch):
    """Adding a target to skill-bridge.yaml must not need a watch restart."""
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "demo")
    hermes = global_skill_root(AgentFormat.HERMES)
    cursor = global_skill_root(AgentFormat.CURSOR)
    config_path = tmp_path / "skill-bridge.yaml"
    _write_config(config_path, AgentFormat.HERMES)

    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch, "RESCAN_SECONDS", 0.0)
    ticks: list[int] = []

    def sleep(_seconds):
        ticks.append(1)
        if len(ticks) == 1:
            _write_config(config_path, AgentFormat.HERMES, AgentFormat.CURSOR)
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(watch.time, "sleep", sleep)

    watch.watch_from_config(config_path=config_path)

    assert (hermes / "demo" / "SKILL.md").is_file()
    assert (cursor / "demo" / "SKILL.md").is_file()


def test_watch_from_config_records_the_profile_lock_on_trash_entries(
    home, tmp_path, monkeypatch
):
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    source = write_skill(claude, "demo")
    config_path = tmp_path / "skill-bridge.yaml"
    _write_config(config_path, AgentFormat.HERMES)
    sync_profile(load_config(config_path).get_profile(None))
    source_md = source / "SKILL.md"
    source_md.write_text(
        source_md.read_text(encoding="utf-8") + "\nNew line.\n", encoding="utf-8"
    )
    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch.time, "sleep", interrupt_sleep)

    watch.watch_from_config(config_path=config_path)

    entries = [entry for entry in list_trash() if entry.action == "sync"]
    assert len(entries) == 1
    assert lock_path(config_path) in entries[0].lock_paths


def test_a_config_caught_mid_save_keeps_the_last_good_profile(
    home, tmp_path, monkeypatch
):
    """A half-written config is not an error, and the next save is applied."""
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "demo")
    hermes = global_skill_root(AgentFormat.HERMES)
    config_path = tmp_path / "skill-bridge.yaml"
    _write_config(config_path, AgentFormat.HERMES)
    good = config_path.read_text(encoding="utf-8")

    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch, "RESCAN_SECONDS", 0.0)
    ticks: list[int] = []

    def sleep(_seconds):
        ticks.append(1)
        if len(ticks) == 1:
            config_path.write_text(
                "profiles:\n  auto-import:\n    sources: [auto\n", encoding="utf-8"
            )
        elif len(ticks) == 2:
            config_path.write_text(good, encoding="utf-8")
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(watch.time, "sleep", sleep)

    watch.watch_from_config(config_path=config_path)

    assert observer.stopped and observer.joined
    assert (hermes / "demo" / "SKILL.md").is_file()


def test_install_all_profile_watches_the_targets_it_imports_from(home):
    """`install --all` targets every harness, so those are the only sources."""
    formats = [AgentFormat.CLAUDE_CODE, AgentFormat.CURSOR, AgentFormat.HERMES]
    for fmt in formats:
        write_skill(global_skill_root(fmt), fmt.value)

    profile = auto_import_config(formats).get_profile(None)

    assert watch.watch_roots(profile) == [global_skill_root(fmt) for fmt in formats]


def test_watch_profile_schedules_every_all_target(home, monkeypatch):
    formats = [AgentFormat.CLAUDE_CODE, AgentFormat.CURSOR, AgentFormat.HERMES]
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "fan-out")
    # `install --all` only targets harnesses whose skill directory exists.
    for fmt in formats[1:]:
        global_skill_root(fmt).mkdir(parents=True, exist_ok=True)
    profile = auto_import_config(formats).get_profile(None)

    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch.time, "sleep", interrupt_sleep)

    watch.watch_profile(profile)

    assert sorted(observer.scheduled) == sorted(
        str(global_skill_root(fmt)) for fmt in formats
    )


def test_a_harness_installed_mid_watch_becomes_a_target_too(home, monkeypatch):
    """A folder that appears under a running --all watch must be fed, not only read.

    Targets are a snapshot of the harnesses that existed when `install --all`
    wrote the profile, while sources are resolved live, so a harness installed
    mid-watch used to feed the sync without ever receiving anything.
    """
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "existing")
    global_skill_root(AgentFormat.HERMES).mkdir(parents=True, exist_ok=True)
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)
    cursor = global_skill_root(AgentFormat.CURSOR)

    observer = FakeObserver()
    monkeypatch.setattr(
        watch, "_try_watchdog", lambda: (FakeEventHandler, lambda: observer)
    )
    monkeypatch.setattr(watch, "RESCAN_SECONDS", 0.0)
    ticks: list[int] = []

    def sleep(_seconds):
        ticks.append(1)
        if len(ticks) == 1:
            write_skill(cursor, "brand-new")  # Cursor is installed mid-watch
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(watch.time, "sleep", sleep)

    watch.watch_profile(profile)

    assert (cursor / "existing" / "SKILL.md").is_file()
    for fmt in (AgentFormat.CLAUDE_CODE, AgentFormat.HERMES):
        assert (global_skill_root(fmt) / "brand-new" / "SKILL.md").is_file()


def test_deleting_a_skill_removes_the_copies_it_generated(home):
    """A deleted source must not leave generated copies in other harnesses.

    `sync` refreshes copies but never deletes, so without a prune the skill
    stayed everywhere until someone ran `sync --prune` by hand. A hand-written
    skill has no marker proving where it came from, so it is never a candidate.
    """
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    write_skill(claude, "doomed")
    write_skill(hermes, "native")
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)
    handler = watch.SkillWatchHandler(profile, debounce_seconds=0)
    handler.trigger("startup", force=True)
    assert (hermes / "doomed" / "SKILL.md").is_file()

    shutil.rmtree(claude / "doomed")
    handler.trigger("deleted", changed_paths=[claude / "doomed"])

    assert not (hermes / "doomed").exists()
    assert (hermes / "native" / "SKILL.md").is_file()


def test_renaming_a_skill_replaces_its_copies_with_the_new_name(home):
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    old = write_skill(claude, "old-name")
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)
    handler = watch.SkillWatchHandler(profile, debounce_seconds=0)
    handler.trigger("startup", force=True)
    assert (hermes / "old-name" / "SKILL.md").is_file()

    new = claude / "new-name"
    old.rename(new)
    (new / "SKILL.md").write_text(
        "---\nname: new-name\ndescription: Renamed while watched.\n---\n\n# New\n",
        encoding="utf-8",
    )

    handler.trigger("moved", changed_paths=[old, new])

    assert not (hermes / "old-name").exists()
    assert (hermes / "new-name" / "SKILL.md").is_file()


def test_a_pruned_copy_comes_back_from_a_surviving_harness(home):
    """A prune is followed by the normal sync, so a copy another source still
    backs is rebuilt from it instead of vanishing with the deleted copy."""
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    cursor = global_skill_root(AgentFormat.CURSOR)
    write_skill(claude, "demo")
    write_skill(hermes, "demo")
    (hermes / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: The surviving copy.\n---\n\n# Surviving\n",
        encoding="utf-8",
    )
    profile = SyncProfile(
        name="two-sources",
        sources=[
            SkillLocation(format=AgentFormat.CLAUDE_CODE, path=claude),
            SkillLocation(format=AgentFormat.HERMES, path=hermes),
        ],
        targets=[SkillLocation(format=AgentFormat.CURSOR, path=cursor)],
    )
    handler = watch.SkillWatchHandler(profile, debounce_seconds=0)
    handler.trigger("startup", force=True)
    synced = cursor / "demo" / "SKILL.md"
    assert "Surviving" not in synced.read_text(encoding="utf-8")  # Claude came first

    shutil.rmtree(claude / "demo")
    handler.trigger("deleted", changed_paths=[claude / "demo"])

    assert synced.is_file()
    assert "Surviving" in synced.read_text(encoding="utf-8")
    assert handler.last_error is None


def test_a_deleted_skill_folder_is_reported_as_a_removal(home):
    """A skill folder is a directory event, which used to be dropped."""
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    global_skill_root(AgentFormat.HERMES).mkdir(parents=True, exist_ok=True)
    write_skill(claude, "doomed")
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)
    removed: list[str] = []
    handler = watch.SkillWatchHandler(
        profile,
        debounce_seconds=0,
        on_prune=lambda items: removed.extend(item.skill_name for item in items),
    )
    roots = watch._RootWatcher(FakeObserver(), object(), profile)
    roots.refresh()
    handler.trigger("startup", force=True)
    assert (hermes / "doomed" / "SKILL.md").is_file()

    shutil.rmtree(claude / "doomed")
    watch.dispatch_event(
        handler,
        roots,
        FakeEvent("deleted", str(claude / "doomed"), is_directory=True),
    )

    assert removed == ["doomed"]
    assert not (hermes / "doomed").exists()
    # Deleting the only skill leaves nothing to sync; that is not a failure.
    assert handler.last_error is None


def test_sync_own_writes_do_not_retrigger_the_watch(home):
    """Fanning a change out must not feed the writes back in as new changes."""
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "fan-out")
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.CURSOR, AgentFormat.HERMES]
    ).get_profile(None)

    handler = watch.SkillWatchHandler(profile, debounce_seconds=0)
    handler.trigger("SKILL.md")

    written = global_skill_root(AgentFormat.HERMES) / "fan-out" / "SKILL.md"
    assert written.is_file()
    generated = [
        path
        for root in (
            global_skill_root(AgentFormat.CURSOR),
            global_skill_root(AgentFormat.HERMES),
        )
        for path in root.rglob("*.md")
    ]
    assert generated
    for path in generated:
        assert not handler.should_react(FakeEvent("modified", str(path)))
        assert not handler.should_react(FakeEvent("created", str(path)))

    # A real edit afterwards (different contents) is a change again.
    written.write_text(
        written.read_text(encoding="utf-8") + "\n## Edited\n", encoding="utf-8"
    )
    assert handler.should_react(FakeEvent("modified", str(written)))


def test_replacing_a_watched_copy_does_not_retrigger_the_watch(home):
    """An atomic swap looks like a directory deletion to a watcher.

    `install --all` profiles watch their own targets, and every refresh swaps
    the target copy. Without ignoring that swap, one edit triggered a sync,
    whose own directory event triggered the next one, forever.
    """
    claude = global_skill_root(AgentFormat.CLAUDE_CODE)
    hermes = global_skill_root(AgentFormat.HERMES)
    write_skill(claude, "fan-out")
    hermes.mkdir(parents=True, exist_ok=True)
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.HERMES]
    ).get_profile(None)
    synced: list[tuple] = []
    handler = watch.SkillWatchHandler(
        profile, debounce_seconds=0, on_sync=lambda *args: synced.append(args)
    )
    roots = watch._RootWatcher(FakeObserver(), object(), profile)
    roots.refresh()
    handler.trigger("startup", force=True)
    assert len(synced) == 1

    handler.trigger("edit", force=True, changed_paths=[claude / "fan-out" / "SKILL.md"])
    assert len(synced) == 2
    copy = hermes / "fan-out"
    assert copy.is_dir()

    # The copy is back by the time the event is handled, so this is the swap.
    watch.dispatch_event(
        handler, roots, FakeEvent("deleted", str(copy), is_directory=True)
    )
    assert len(synced) == 2

    # A staging rename is the swap too, even when its source is reported.
    holder = hermes.parent / f"{STAGING_PREFIX}abc"
    watch.dispatch_event(
        handler,
        roots,
        FakeEvent(
            "moved",
            str(holder / "fan-out"),
            is_directory=True,
            dest_path=str(copy),
        ),
    )
    assert len(synced) == 2

    # A real deletion leaves the directory gone, so it still triggers.
    shutil.rmtree(copy)
    watch.dispatch_event(
        handler, roots, FakeEvent("deleted", str(copy), is_directory=True)
    )
    assert len(synced) == 3


def test_edit_in_any_watched_harness_fans_out_from_that_harness(home):
    """The watched root is also a target: an edit there still fans out.

    It must fan out *from the edited copy*: sync otherwise imports each skill
    name from the first harness that has it, which would overwrite the edit.
    """
    write_skill(global_skill_root(AgentFormat.CLAUDE_CODE), "fan-out")
    write_skill(global_skill_root(AgentFormat.CURSOR), "fan-out")
    profile = auto_import_config(
        [AgentFormat.CLAUDE_CODE, AgentFormat.CURSOR, AgentFormat.HERMES]
    ).get_profile(None)

    skill_md = global_skill_root(AgentFormat.CURSOR) / "fan-out" / "SKILL.md"
    skill_md.write_text(
        skill_md.read_text(encoding="utf-8") + "\n## From cursor\n", encoding="utf-8"
    )

    handler = watch.SkillWatchHandler(profile, debounce_seconds=0)
    assert handler.should_react(FakeEvent("modified", str(skill_md)))

    handler.trigger("SKILL.md", changed_paths=[skill_md])

    for fmt in (AgentFormat.CLAUDE_CODE, AgentFormat.HERMES):
        copied = global_skill_root(fmt) / "fan-out" / "SKILL.md"
        assert "## From cursor" in copied.read_text(encoding="utf-8")


def test_skill_dir_containing_finds_the_skill_around_a_changed_file(home):
    root = global_skill_root(AgentFormat.CLAUDE_CODE)
    skill_dir = write_skill(root, "nested")
    nested = skill_dir / "references" / "deep" / "guide.md"
    nested.parent.mkdir(parents=True)
    nested.write_text("# Guide\n", encoding="utf-8")

    assert watch.skill_dir_containing(nested, root) == skill_dir
    assert watch.skill_dir_containing(root / "loose.md", root) is None
    assert (
        watch.skill_dir_containing(nested, global_skill_root(AgentFormat.HERMES))
        is None
    )
