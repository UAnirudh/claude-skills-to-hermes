"""Live watch mode — re-sync skills when any source harness changes."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

from skill_bridge.config import SkillLocation, SyncProfile, load_config
from skill_bridge.converter import STAGING_PREFIX
from skill_bridge.locking import (
    DEFAULT_LOCK_WAIT,
    LockTimeout,
    exclusive_run,
    lock_path,
)
from skill_bridge.models import ConversionResult
from skill_bridge.provenance import is_bridge_generated
from skill_bridge.prune import RemovalItem, apply_removals, plan_removals
from skill_bridge.remote import (
    GitSource,
    RefreshFailure,
    RemoteError,
    checkout,
    checkout_commit,
    checkout_dir,
)
from skill_bridge.sync import (
    merge_written,
    profile_sources,
    sources_include_targets,
    sync_changed_skill,
    sync_profile,
)
from skill_bridge.trash import trash_batch

#: How often to look for harness directories that appeared after startup.
RESCAN_SECONDS = 2.0
#: How often the loop checks for debounced work.
TICK_SECONDS = 0.5

WATCHED_SUFFIXES = {".md", ".py", ".sh", ".yaml", ".yml", ".json", ".toml"}

#: watchdog reports plain reads too. Reacting to those makes a sync trigger
#: itself, because syncing reads the source SKILL.md (infinite loop).
WRITE_EVENT_TYPES = {"created", "modified", "moved", "deleted"}

#: A path that went away. A generated copy elsewhere may now be an orphan.
REMOVAL_EVENT_TYPES = {"deleted", "moved"}


def _try_watchdog():
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        return FileSystemEventHandler, Observer
    except ImportError as exc:
        raise ImportError(
            "Watch mode requires watchdog. Install with: pip install skill-bridge[watch]"
        ) from exc


def is_relevant_event(event) -> bool:
    """True only for a write to a skill file we care about."""
    if getattr(event, "is_directory", False):
        return False
    if getattr(event, "event_type", "") not in WRITE_EVENT_TYPES:
        return False
    return Path(str(getattr(event, "src_path", ""))).suffix in WATCHED_SUFFIXES


def git_sources(profile: SyncProfile) -> list[SkillLocation]:
    """The profile's git sources: repositories a watch checks out to read."""
    locations = profile.sources or ([profile.source] if profile.source else [])
    return [location for location in locations if location.git is not None]


@dataclass(frozen=True)
class GitUpdate:
    """A git source whose checkout moved to a new commit."""

    git: GitSource
    before: str | None
    after: str

    def describe(self) -> str:
        """One line naming the repository and the commit it now sits on."""
        if self.before is None:
            return f"{self.git.label} checked out at {self.after[:12]}"
        return f"{self.git.label} moved to {self.after[:12]}"


def _notify(on_error, error: Exception) -> None:
    """Call a fetch-error callback without letting it stop the watch."""
    if on_error is None:
        return
    try:
        on_error(error)
    except Exception:  # noqa: BLE001 - keep the timer running
        return


def fetch_git_updates(
    profile: SyncProfile,
    *,
    on_error=None,
) -> list[GitUpdate]:
    """Fetch each git source and report the ones that moved to a new commit.

    `watch --fetch-interval` runs this on a timer. A source that cannot be
    fetched is reported through ``on_error`` and skipped: one unreachable
    repository must not stop the watch or keep the other sources updating.
    """
    updates: list[GitUpdate] = []
    for location in git_sources(profile):
        git = location.git
        assert git is not None
        before = checkout_commit(git)
        failures: list[RefreshFailure] = []
        try:
            checkout(git, refresh=True, failures=failures)
        except (RemoteError, LockTimeout) as exc:
            _notify(on_error, exc)
            continue
        if failures:
            for failure in failures:
                _notify(on_error, RemoteError(failure.describe()))
            continue
        after = checkout_commit(git)
        if after is not None and after != before:
            updates.append(GitUpdate(git=git, before=before, after=after))
    return updates


def watch_roots(profile: SyncProfile, *, allow_fetch: bool = True) -> list[Path]:
    """Directories this profile should watch.

    Resolved from the profile itself, so profiles written by ``install``
    (``sources: auto``) keep working as harnesses are added or removed.
    Destination directories are excluded: several harnesses share
    ``.agents/skills``, and watching the output would make a sync trigger
    itself forever.

    The exception is an ``install --all`` profile, whose targets are also its
    only sources: excluding them would leave nothing to watch. Those roots are
    watched, and the handler ignores the files its own sync just wrote
    (:meth:`SkillWatchHandler.should_react`), so a change fans out once instead
    of re-triggering itself.

    ``allow_fetch=False`` is `watch --offline`: a git source already in the
    cache is watched as it stands, and one that is not there is an error rather
    than a clone.
    """
    if sources_include_targets(profile):
        targets: set[str] = set()
    else:
        targets = {os.path.realpath(target.path) for target in profile.targets}
    roots: list[Path] = []
    seen: set[str] = set()

    for location in profile_sources(profile, allow_fetch=allow_fetch):
        if not location.path.is_dir():
            continue
        real = os.path.realpath(location.path)
        if real in targets or real in seen:
            continue
        seen.add(real)
        roots.append(location.path)
    return roots


class _RootWatcher:
    """Keep the observer watching the profile's source roots as they change.

    A harness directory is routinely deleted and recreated — reinstalling a
    harness, switching branches, ``rm -rf ~/.claude`` — and the kernel drops
    the watch when that happens. Remembering only the paths that were
    scheduled once meant such a directory was never watched again, so a root
    that disappears is forgotten here and scheduled again when it comes back.
    """

    def __init__(
        self, observer, events, profile: SyncProfile, *, allow_fetch: bool = True
    ) -> None:
        self.observer = observer
        self.events = events
        self.profile = profile
        #: A rescan resolves the profile again; offline must survive it so a
        #: watcher started with --offline never clones behind the user's back.
        self.allow_fetch = allow_fetch
        #: Real path of each watched root, and the watch the observer returned.
        self.watches: dict[str, object] = {}

    def forget(self, path: str) -> None:
        """Drop the watch on a root that was deleted or moved under us.

        The kernel removes the watch with the directory, and no event will ever
        come from there again. Forgetting it here means the next rescan arms it
        again if the directory comes back before that rescan runs.
        """
        watch = self.watches.pop(os.path.realpath(path), None)
        if watch is None:
            return
        try:
            self.observer.unschedule(watch)
        except (KeyError, OSError):
            pass  # already gone: the kernel dropped it with the directory

    def refresh(self) -> list[Path]:
        """Watch exactly the roots the profile names; returns those just armed.

        A root that vanished is dropped, and so is one the profile no longer
        covers: editing the config of a running watch changes its sources, and
        the ones it stopped naming must stop feeding it.
        """
        wanted = {
            os.path.realpath(root): root
            for root in watch_roots(self.profile, allow_fetch=self.allow_fetch)
        }
        for real, watch in list(self.watches.items()):
            if real in wanted and Path(real).is_dir():
                continue
            try:
                self.observer.unschedule(watch)
            except (KeyError, OSError):
                pass  # already gone: the kernel dropped it with the directory
            del self.watches[real]

        added: list[Path] = []
        for real, root in wanted.items():
            if real in self.watches:
                continue
            try:
                watch = self.observer.schedule(self.events, str(root), recursive=True)
            except OSError:
                continue  # vanished between listing and scheduling: next rescan
            self.watches[real] = watch
            added.append(root)
        return added


def add_new_targets(
    profile: SyncProfile, new_roots: list[Path], *, allow_fetch: bool = True
) -> None:
    """Target harness folders that appeared while this watch was running.

    An ``install --all`` profile's ``targets`` are the harnesses that existed
    when it was written, while its ``sources`` are resolved live. A harness
    installed afterwards therefore became a source at once and never a target:
    it fed the sync and nothing was ever written into it. Only folders that
    appeared during this run are added, so a target ``uninstall`` dropped from
    the config before watch started stays dropped.
    """
    if not new_roots or not sources_include_targets(profile):
        return
    appearing = {os.path.realpath(root) for root in new_roots}
    targeted = {os.path.realpath(target.path) for target in profile.targets}
    for location in profile_sources(profile, allow_fetch=allow_fetch):
        real = os.path.realpath(location.path)
        # profile_sources already resolves one location per real directory.
        if real not in appearing or real in targeted:
            continue
        profile.targets.append(location)


def skill_dir_containing(path: Path, root: Path) -> Path | None:
    """The skill directory holding ``path`` under ``root``, if there is one."""
    try:
        path = Path(path).resolve()
        root = Path(root).resolve()
        path.relative_to(root)
    except (OSError, ValueError):
        return None
    for candidate in (path, *path.parents):
        if (candidate / "SKILL.md").is_file() or (candidate / "skill.md").is_file():
            return candidate
        if candidate == root:
            break
    return None


def _fingerprint(path: str) -> tuple[int, int] | None:
    """Identity of a file's current contents (mtime and size), if it exists."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _config_reload(
    path: Path | None, profile_name: str | None
) -> Callable[[], SyncProfile | None]:
    """A reload function that re-reads a config file once it changes.

    Editors write a config in more than one step, so a file caught mid-save is
    not an error: the last good profile stays in use and the next change is
    tried again. Comparing fingerprints is what keeps a rescan from re-parsing
    the same YAML every couple of seconds.
    """
    seen = _fingerprint(str(path)) if path is not None else None

    def reload() -> SyncProfile | None:
        nonlocal seen
        if path is None:
            return None
        fingerprint = _fingerprint(str(path))
        if fingerprint is None or fingerprint == seen:
            return None
        seen = fingerprint
        try:
            return load_config(path).get_profile(profile_name)
        except (OSError, ValueError, KeyError, yaml.YAMLError):
            return None  # half-written or edited mid-way: try the next change

    return reload


class SkillWatchHandler:
    """Debounce filesystem events and trigger sync."""

    def __init__(
        self,
        profile: SyncProfile,
        *,
        debounce_seconds: float = 1.0,
        on_sync=None,
        on_error=None,
        on_prune=None,
        merge: bool = False,
        allow_fetch: bool = True,
        profile_lock: Path | None = None,
        lock_wait: float = DEFAULT_LOCK_WAIT,
    ) -> None:
        self.profile = profile
        self.debounce_seconds = debounce_seconds
        #: The profile lock sync uses, held around each sync and prune.
        self.profile_lock = profile_lock
        self.lock_wait = lock_wait
        #: Combine copies edited in more than one harness instead of picking one.
        self.merge = merge
        #: False for `watch --offline`: a git source missing from the cache is
        #: an error rather than a clone. Syncs always read the cache: watch
        #: only fetches when started with --fetch-interval.
        self.allow_fetch = allow_fetch
        self.on_sync = on_sync
        self.on_error = on_error
        self.on_prune = on_prune
        self.last_error: Exception | None = None
        self._last_run = 0.0
        self._pending = False
        #: Held while a sync runs, so the watchdog thread and the main loop
        #: cannot start two of them at once.
        self._sync_lock = threading.Lock()
        self._pending_paths: list[Path] = []
        #: Fingerprints of the files this sync wrote, so the events caused by
        #: those writes do not start another sync.
        self._own_writes: dict[str, tuple[int, int]] = {}

    def _changed_skill(self, path: Path) -> tuple[SkillLocation, Path] | None:
        """Where a changed file came from, so its own harness leads the sync.

        An ``install --all`` profile targets every harness, and sync otherwise
        imports each skill name from the first harness that has it. Fanning out
        the copy the user just edited keeps the edit instead of overwriting it
        with another harness's older copy.
        """
        for location in profile_sources(self.profile, allow_fetch=self.allow_fetch):
            skill_dir = skill_dir_containing(path, location.path)
            if skill_dir is not None:
                return location, skill_dir
        return None

    def prune(self) -> list[RemovalItem]:
        """Delete generated copies whose source was deleted or renamed.

        ``sync`` refreshes copies but never deletes, so a skill removed in one
        harness would otherwise live on in every other one. This is the same
        guarded plan ``sync --prune`` runs: a copy is a candidate only when its
        marker records a source that is provably gone, so a hand-written skill
        is never touched.
        """
        removed = apply_removals(
            plan_removals(self.profile.targets, stale_only=True).items
        )
        if removed:
            self._report(self.on_prune, removed)
        return removed

    def _merged_skill(
        self, skill_dir: Path, *, implicit: bool = False
    ) -> list[ConversionResult]:
        """Sync one changed skill with every harness's edited copies merged in.

        `sync_skill_from` fans the copy that just changed out to the others,
        which stops an edit from being overwritten by an older copy — but it
        never combines two. With merge on, the changed skill goes through the
        same three-way merge `sync --merge` runs, scoped to that one skill, so a
        single edit still simply wins and two edits come together. The same
        applies to a copy a merge wrote, which `_sync` routes here on its own:
        resolving a conflict must not write over another harness's edits. That
        route is ``implicit`` — nobody asked for it — so the sync reports the
        copies it combined instead of passing for a plain fan-out.
        """
        try:
            return sync_profile(
                self.profile,
                skill_name=skill_dir.name,
                merge=True,
                implicit_merge=implicit,
                allow_fetch=False,
            )
        except FileNotFoundError:
            return []  # deleted between the event and the sync: prune owns that

    def _sync(self, paths: list[Path]) -> list[ConversionResult]:
        """Prune what a removal orphaned, then sync as usual.

        The sync after a prune is not optional: a skill deleted from one source
        harness can still be held by another, and the copies the prune removed
        have to be rebuilt from it. A profile left with nothing to import is the
        expected end state of deleting the last skill, so it stays quiet.
        """
        present = [path for path in paths if path.exists()]
        if len(present) != len(paths):
            self.prune()
        changed = [self._changed_skill(path) for path in present]
        if not changed or any(item is None for item in changed):
            try:
                if self.merge:
                    return sync_profile(self.profile, merge=True, allow_fetch=False)
                return sync_profile(self.profile, allow_fetch=False)
            except FileNotFoundError:
                if not _sources_exist(self.profile):
                    raise
                # The sources are there, they just hold nothing after the
                # removal: that is the end state of deleting the last skill.
                return []

        results: list[ConversionResult] = []
        seen: set[str] = set()
        for location, skill_dir in changed:
            key = os.path.realpath(skill_dir)
            if key in seen:
                continue
            seen.add(key)
            if self.merge or merge_written(skill_dir):
                results.extend(self._merged_skill(skill_dir, implicit=not self.merge))
            else:
                results.extend(sync_changed_skill(self.profile, location, skill_dir))
        return results

    def should_react(self, event) -> bool:
        """Whether this event is a real edit rather than our own sync's write."""
        if not is_relevant_event(event):
            return False
        return not self.is_own_write(str(getattr(event, "src_path", "")))

    def is_own_write(self, path: str) -> bool:
        """True when ``path`` still holds exactly what a sync wrote."""
        if not self._own_writes:
            return False
        real = os.path.realpath(path)
        expected = self._own_writes.get(real)
        if expected is None:
            return False
        return _fingerprint(real) == expected

    def _remember_writes(self, written: dict[str, tuple[int, int]]) -> None:
        # Keep earlier entries: a debounced burst can span several syncs, and
        # each write is remembered by its own mtime, so a later edit (which
        # changes the mtime) is still seen as a change.
        self._own_writes = {
            path: fingerprint
            for path, fingerprint in {**self._own_writes, **written}.items()
            if _fingerprint(path) is not None
        }

    def record_own_tree(self, root: Path) -> None:
        """Remember every file under ``root`` as this watcher's own write.

        A timer fetch rewrites the git checkout it watches; those events must
        not start a second sync for a change the timer already handled.
        """
        if not Path(root).is_dir():
            return
        written: dict[str, tuple[int, int]] = {}
        for path in (Path(root), *Path(root).rglob("*")):
            if path != Path(root) and not path.is_file():
                continue
            real = os.path.realpath(path)
            fingerprint = _fingerprint(real)
            if fingerprint is not None:
                written[real] = fingerprint
        self._remember_writes(written)

    def _record_own_writes(self, results) -> None:
        written: dict[str, tuple[int, int]] = {}
        for result in results:
            root = getattr(result, "output_dir", None)
            if root is None or not Path(root).is_dir():
                continue
            # The directory itself too: `_swap_into_place` moves the old copy
            # aside and the new one in, so replacing a copy looks like a
            # directory deletion to a watcher. The copy is back right after,
            # and its fingerprint says the replacement is our own write.
            real_root = os.path.realpath(root)
            fingerprint = _fingerprint(real_root)
            if fingerprint is not None:
                written[real_root] = fingerprint
            for path in Path(root).rglob("*"):
                if not path.is_file():
                    continue
                real = os.path.realpath(path)
                fingerprint = _fingerprint(real)
                if fingerprint is not None:
                    written[real] = fingerprint
        self._remember_writes(written)

    def trigger(
        self,
        reason: str = "change",
        *,
        force: bool = False,
        changed_paths: Iterable[Path | str] = (),
    ) -> None:
        """Sync once, unless one is already running or the debounce holds it.

        Called from the watchdog thread and from the main loop, so a sync that
        is already running is never started a second time: an event that
        arrives mid-sync is remembered and run once afterwards instead.
        """
        self._pending_paths.extend(Path(path) for path in changed_paths)
        if not self._sync_lock.acquire(blocking=False):
            self._pending = True
            return
        try:
            now = time.monotonic()
            if not force and now - self._last_run < self.debounce_seconds:
                self._pending = True
                return
            paths, self._pending_paths = self._pending_paths, []
            self._last_run = now
            self._pending = False
            try:
                if self.profile_lock is None:
                    results = self._sync(paths)
                else:
                    with (
                        exclusive_run(self.profile_lock, wait=self.lock_wait),
                        trash_batch(lock_paths=[self.profile_lock]),
                    ):
                        results = self._sync(paths)
            except Exception as exc:  # noqa: BLE001 - keep the watcher alive
                self.last_error = exc
                self._report(self.on_error, exc)
                return
            self.last_error = None
            self._record_own_writes(results)
            self._report(self.on_sync, reason, results)
        finally:
            self._sync_lock.release()

    def _report(self, callback, *args) -> None:
        """Call a user callback without letting it stop the watcher.

        `on_sync` usually prints, and printing to a closed pipe raises; that
        must end the one sync, not the watching.
        """
        if callback is None:
            return
        try:
            callback(*args)
        except Exception as exc:  # noqa: BLE001 - the watcher outlives it
            self.last_error = exc

    def flush_pending(self) -> None:
        if self._pending:
            self.trigger("debounced")


def _sources_exist(profile: SyncProfile) -> bool:
    """Whether the profile still names a source directory that exists.

    It separates "the last skill was deleted" from "nothing is configured":
    both leave a sync with nothing to convert, but only the first is the
    expected end state of a removal.
    """
    locations = (
        profile_sources(profile)
        if profile.auto_sources
        else (profile.sources or ([profile.source] if profile.source else []))
    )
    return any(location.path.is_dir() for location in locations)


def _inside_staging(path: str) -> bool:
    """True when ``path`` sits in a conversion's staging holder."""
    if not path:
        return False
    return any(part.startswith(STAGING_PREFIX) for part in Path(path).parts[:-1])


def _own_directory_change(handler: SkillWatchHandler, src: str, moved_to: str) -> bool:
    """True when a directory removal is this watcher's own copy being replaced.

    `_swap_into_place` renames the old copy aside and the new one into place,
    so refreshing a watched target looks like a directory deletion followed by
    a creation. The copy is back by the time the event is handled, carries the
    provenance marker, and on some platforms the event is the staging rename
    itself. None of that is a skill a person deleted.
    """
    if _inside_staging(src) or _inside_staging(moved_to):
        return True
    if handler.is_own_write(src):
        return True
    path = Path(src)
    return path.is_dir() and is_bridge_generated(path)


def dispatch_event(handler: SkillWatchHandler, roots: _RootWatcher, event) -> None:
    """Route one watchdog event: forget dead roots, prune and sync a removal.

    A skill folder is a directory, so deleting or renaming one arrives as a
    directory event; those used to be dropped after the root bookkeeping, which
    left the copies it generated in the other harnesses behind.
    """
    event_type = getattr(event, "event_type", "")
    src = str(getattr(event, "src_path", ""))
    moved_to = str(getattr(event, "dest_path", "") or "")
    if getattr(event, "is_directory", False):
        if event_type in REMOVAL_EVENT_TYPES:
            # Deleting or moving a watched root takes its kernel watch with it,
            # and nothing from there is reported again. Forget it now, so the
            # next rescan re-arms it if the directory comes back.
            roots.forget(src)
            if _own_directory_change(handler, src, moved_to):
                return
            handler.trigger(
                Path(src).name,
                changed_paths=[src, moved_to] if moved_to else [src],
            )
        return
    if handler.should_react(event):
        handler.trigger(
            Path(src).name,
            changed_paths=[src, moved_to] if moved_to else [src],
        )


def watch_profile(
    profile: SyncProfile,
    *,
    debounce_seconds: float = 1.0,
    on_sync=None,
    on_error=None,
    on_prune=None,
    on_fetch_error=None,
    reload: Callable[[], SyncProfile | None] | None = None,
    merge: bool = False,
    allow_fetch: bool = True,
    fetch_interval: float | None = None,
    profile_lock: Path | None = None,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> None:
    """Block and watch every source directory until interrupted.

    ``reload`` is asked at each rescan; returning a profile replaces the one
    being watched (targets, sources and validation follow the config file),
    returning None means nothing changed. ``merge`` survives a reload: it is how
    this run was started, not something the config describes. ``allow_fetch``
    survives it too: `--offline` says this run never touches the network, which
    no config edit can change. ``fetch_interval`` is `--fetch-interval`: every
    that many seconds each git source is fetched and a sync runs when a
    checkout moves to a new commit. It also survives a reload; None stays
    offline.
    """
    if not profile.targets:
        raise RuntimeError(f"Profile '{profile.name}' has no targets to sync to")

    FileSystemEventHandler, Observer = _try_watchdog()

    handler = SkillWatchHandler(
        profile,
        debounce_seconds=debounce_seconds,
        on_sync=on_sync,
        on_error=on_error,
        on_prune=on_prune,
        merge=merge,
        allow_fetch=allow_fetch,
        profile_lock=profile_lock,
        lock_wait=lock_wait,
    )

    class Handler(FileSystemEventHandler):
        def on_any_event(self, event) -> None:
            dispatch_event(handler, roots, event)

    events = Handler()
    observer = Observer()
    roots = _RootWatcher(observer, events, profile, allow_fetch=allow_fetch)
    started = False
    try:
        # Convert anything that was already there (e.g. `watch` started after
        # new harnesses were installed) and never miss an event during that
        # first pass.
        has_roots = roots.refresh()
        observer.start()
        started = True
        if has_roots:
            handler.trigger("startup", force=True)

        last_scan = time.monotonic()
        last_fetch = last_scan
        while True:
            time.sleep(TICK_SECONDS)
            if not observer.is_alive():
                # Pretending to watch is worse than stopping: the OS refused
                # or lost the watch (inotify limits, a root removed under it).
                raise RuntimeError(
                    "watch stopped: the file-system observer is no longer running"
                )
            handler.flush_pending()
            now = time.monotonic()
            if now - last_scan >= RESCAN_SECONDS:
                last_scan = now
                new_roots = roots.refresh()
                fresh = reload() if reload is not None else None
                if fresh is not None:
                    # The config is the profile now, so editing it needs no
                    # restart: re-arm the roots it names and sync what changed.
                    profile = fresh
                    if not profile.watch:
                        raise RuntimeError(f"Profile '{profile.name}' has watch: false")
                    handler.profile = profile
                    roots.profile = profile
                    new_roots = roots.refresh()
                if new_roots:
                    # Skills may already exist in a harness installed mid-watch;
                    # there will be no filesystem event for them. An --all
                    # profile also has to write into it, not just read it.
                    add_new_targets(profile, new_roots, allow_fetch=allow_fetch)
                if fresh is not None:
                    handler.trigger("config changed", force=True)
                elif new_roots:
                    handler.trigger("new source harness", force=True)
            if fetch_interval and now - last_fetch >= fetch_interval:
                last_fetch = now
                updates = fetch_git_updates(profile, on_error=on_fetch_error)
                if updates:
                    for update in updates:
                        handler.record_own_tree(checkout_dir(update.git))
                    handler.trigger(
                        "new commit: " + "; ".join(u.describe() for u in updates),
                        force=True,
                    )
    except KeyboardInterrupt:
        pass
    finally:
        # Always release the observer thread: leaving it behind after an error
        # keeps the process alive while nothing is being watched.
        observer.stop()
        if started:
            observer.join()


def watch_from_config(
    profile_name: str | None = None,
    config_path: Path | None = None,
    *,
    debounce_seconds: float = 1.0,
    on_sync=None,
    on_error=None,
    on_prune=None,
    on_fetch_error=None,
    merge: bool = False,
    allow_fetch: bool = True,
    fetch_interval: float | None = None,
) -> None:
    config = load_config(config_path)
    profile = config.get_profile(profile_name)
    if not profile.watch:
        raise RuntimeError(f"Profile '{profile.name}' has watch: false")
    watch_profile(
        profile,
        debounce_seconds=debounce_seconds,
        on_sync=on_sync,
        on_error=on_error,
        on_prune=on_prune,
        on_fetch_error=on_fetch_error,
        reload=_config_reload(config.config_path, profile_name),
        merge=merge,
        allow_fetch=allow_fetch,
        fetch_interval=fetch_interval,
        profile_lock=lock_path(config.config_path),
    )
