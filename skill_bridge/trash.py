"""Recoverable trash for copies removed or replaced by skill-bridge.

``sync --prune`` and ``uninstall`` move a generated copy into the trash instead
of deleting it. Conflict resolution copies each conflicted skill into the trash
before it writes the chosen result. ``skill-bridge restore`` lists those entries
and puts a copy back at the path it came from.

The trash lives beside the conversion cache by default, so the existing
``SKILL_BRIDGE_CACHE_DIR`` isolation also keeps tests apart. Set
``SKILL_BRIDGE_TRASH_DIR`` to keep it somewhere else. A restored entry is
removed from the trash; an entry whose original path is occupied is kept until
the caller passes ``--force``.

An entry writes an intent record before it moves a copy and writes the final
metadata after the move. If the process stops between those steps, ``restore``
reads the intent record and still lists the copy.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from skill_bridge.locking import (
    DEFAULT_LOCK_WAIT,
    exclusive_locks,
    exclusive_run,
    lock_path,
)
from skill_bridge.provenance import is_bridge_generated
from skill_bridge.utils import STAGING_PREFIX, atomic_write_text

#: Overrides where trash entries live. Tests point it at a temporary directory.
TRASH_ENV = "SKILL_BRIDGE_TRASH_DIR"

#: Directory under the cache root that holds trash entries.
TRASH_DIR = "trash"

#: Overrides the automatic size cap. Accepts the same sizes as --max-size.
TRASH_MAX_BYTES_ENV = "SKILL_BRIDGE_TRASH_MAX_BYTES"

#: Overrides the automatic entry-count cap.
TRASH_MAX_ENTRIES_ENV = "SKILL_BRIDGE_TRASH_MAX_ENTRIES"

#: Overrides the automatic age cap. Accepts values such as ``30d`` or ``12h``.
TRASH_MAX_AGE_ENV = "SKILL_BRIDGE_TRASH_MAX_AGE"

#: Default cap for the whole trash. New entries prune the oldest ones to fit.
MAX_BYTES = 100 * 1024 * 1024

#: Default number of entries the trash keeps.
MAX_ENTRIES = 200

#: Default age after which an old entry is removed automatically.
MAX_AGE = timedelta(days=30)

META_FILENAME = "meta.json"
INTENT_FILENAME = "intent.json"
COPY_DIRNAME = "copy"

#: The batch id of the operation currently saving trash entries, if any.
_current_batch: str | None = None

#: Profile locks for the operation currently saving trash entries.
_current_lock_paths: tuple[Path, ...] = ()


class TrashError(RuntimeError):
    """A trash entry cannot be found, read, or restored."""


def trash_root() -> Path:
    """The directory trash entries live in."""
    override = os.environ.get(TRASH_ENV)
    if override:
        return Path(override).expanduser()
    from skill_bridge.cache import cache_root

    return cache_root() / TRASH_DIR


def trash_lock_path() -> Path:
    """The lock that guards every change to the trash."""
    root = trash_root()
    return root.with_name(f"{root.name}.lock")


def _normal_lock_paths(paths: Iterable[Path]) -> tuple[Path, ...]:
    """Absolute, unique lock paths in the order they were given."""
    unique: dict[str, Path] = {}
    for path in paths:
        absolute = Path(os.path.abspath(path))
        unique.setdefault(os.path.normcase(str(absolute)), absolute)
    return tuple(unique.values())


def _snapshot_lock_paths(
    config_snapshots: Iterable[tuple[Path, str]],
) -> tuple[Path, ...]:
    """Profile locks that govern the config files in a snapshot list."""
    return tuple(lock_path(config_path) for config_path, _text in config_snapshots)


@contextmanager
def trash_batch(*, lock_paths: Iterable[Path] | None = None) -> Iterator[str]:
    """Group every trash entry saved inside the block under one batch id.

    A nested block reuses the outer batch, so a sync that calls a conversion
    helper still records one undoable operation. ``lock_paths`` names the
    profile locks held by the operation, so a later restore can take the same
    locks; nested blocks add to them for the length of the inner block.
    """
    global _current_batch, _current_lock_paths
    extra = _normal_lock_paths(lock_paths or ())
    if _current_batch is not None:
        previous = _current_lock_paths
        _current_lock_paths = _normal_lock_paths((*previous, *extra))
        try:
            yield _current_batch
        finally:
            _current_lock_paths = previous
        return
    token = _new_id()
    _current_batch = token
    _current_lock_paths = extra
    try:
        yield token
    finally:
        _current_batch = None
        _current_lock_paths = ()


@dataclass(frozen=True)
class TrashEntry:
    """One copy or file kept in the trash, with where it came from."""

    id: str
    skill_name: str
    target_format: str
    original_path: Path
    reason: str
    action: str
    trashed_at: str
    entry_dir: Path
    copy_dir: Path
    source_path: Path | None = None
    batch_id: str | None = None
    #: Config files as they were before the operation, with their text.
    config_snapshots: tuple[tuple[Path, str], ...] = ()
    #: Profile locks held by the operation that saved this copy.
    lock_paths: tuple[Path, ...] = ()
    #: ``dir`` for a skill copy, ``file`` for a single file or symbolic link.
    kind: str = "dir"
    #: True when the user pinned the entry so pruning keeps it.
    pinned: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "skill": self.skill_name,
            "target": self.target_format,
            "original-path": str(self.original_path),
            "reason": self.reason,
            "action": self.action,
            "trashed-at": self.trashed_at,
        }
        if self.source_path is not None:
            data["source-path"] = str(self.source_path)
        if self.batch_id is not None:
            data["batch-id"] = self.batch_id
        if self.config_snapshots:
            data["config-snapshots"] = [
                {"path": str(path), "text": text}
                for path, text in self.config_snapshots
            ]
        if self.lock_paths:
            data["lock-paths"] = [str(path) for path in self.lock_paths]
        if self.kind != "dir":
            data["kind"] = self.kind
        if self.pinned:
            data["pinned"] = True
        return data


def _format_value(value: object) -> str:
    """A harness format as its string id, whether enum or plain text."""
    return str(getattr(value, "value", value))


def _new_id() -> str:
    """A sortable, unique entry id: UTC timestamp plus a short random suffix."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]?i?b?)?\s*$", re.IGNORECASE)
_SIZE_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "ki": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mi": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gi": 1024**3,
    "gib": 1024**3,
    "t": 1024**4,
    "tb": 1024**4,
    "ti": 1024**4,
    "tib": 1024**4,
}

_AGE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*$", re.IGNORECASE)
_AGE_UNITS = {
    "": 1,
    "s": 1,
    "m": 60,
    "h": 60 * 60,
    "d": 24 * 60 * 60,
    "w": 7 * 24 * 60 * 60,
}


def parse_size(text: str) -> int:
    """Parse a human size such as ``100MB`` or ``1.5GiB`` into bytes."""
    match = _SIZE_RE.match(str(text))
    if match is None:
        raise ValueError(
            f"invalid size '{text}'; use a number with B, KB, MB, GB or TB"
        )
    value = float(match.group(1))
    unit = (match.group(2) or "").lower()
    if unit not in _SIZE_UNITS:
        raise ValueError(
            f"invalid size '{text}'; use a number with B, KB, MB, GB or TB"
        )
    return int(value * _SIZE_UNITS[unit])


def parse_age(text: str) -> timedelta:
    """Parse an age such as ``30d`` or ``12h`` into a timedelta."""
    match = _AGE_RE.match(str(text))
    if match is None:
        raise ValueError(f"invalid age '{text}'; use a number with s, m, h, d or w")
    value = float(match.group(1))
    unit = (match.group(2) or "s").lower()
    if unit not in _AGE_UNITS:
        raise ValueError(f"invalid age '{text}'; use a number with s, m, h, d or w")
    return timedelta(seconds=value * _AGE_UNITS[unit])


def trash_max_bytes() -> int:
    """The automatic trash cap, from the environment or the default."""
    raw = os.environ.get(TRASH_MAX_BYTES_ENV)
    if raw:
        try:
            return parse_size(raw)
        except ValueError:
            pass
    return MAX_BYTES


def trash_max_entries() -> int:
    """The automatic entry-count cap, from the environment or the default."""
    raw = os.environ.get(TRASH_MAX_ENTRIES_ENV)
    if raw:
        try:
            value = int(raw)
        except ValueError:
            pass
        else:
            if value >= 0:
                return value
    return MAX_ENTRIES


def trash_max_age() -> timedelta:
    """The automatic age cap, from the environment or the default."""
    raw = os.environ.get(TRASH_MAX_AGE_ENV)
    if raw:
        try:
            return parse_age(raw)
        except ValueError:
            pass
    return MAX_AGE


def _tree_size(path: Path) -> int:
    """Bytes of every file under one trash entry."""
    total = 0
    try:
        for item in path.rglob("*"):
            if item.is_dir():
                continue
            try:
                total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def trash_entry_size(entry: TrashEntry) -> int:
    """Bytes one trash entry holds."""
    return _tree_size(entry.entry_dir)


def trash_size(entries: Iterable[TrashEntry] | None = None) -> int:
    """Bytes the trash holds, or the entries given."""
    items = list_trash() if entries is None else entries
    return sum(trash_entry_size(entry) for entry in items)


def _remove_tree(path: Path) -> None:
    """Remove a tree, including read-only files git or Windows may leave."""
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            item = Path(root) / name
            if item.is_symlink():
                continue  # chmod would change the link's target, not the link
            try:
                os.chmod(item, 0o700)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write JSON through a temporary file and rename it into place."""
    atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def _write_meta(entry_dir: Path, data: dict[str, Any]) -> None:
    _write_json_atomic(entry_dir / META_FILENAME, data)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _copy_exists(copy_dir: Path, kind: str) -> bool:
    """Whether a trashed copy, file, or link is present at ``copy_dir``."""
    if kind == "file":
        return copy_dir.is_file() or copy_dir.is_symlink()
    if kind == "dir":
        return copy_dir.is_dir()
    return False


def _copy_manifest(entry_dir: Path, copy_dir: Path, kind: str) -> list[dict[str, Any]]:
    """Paths, sizes and link targets of a saved copy, for restore checks."""
    if kind == "file":
        relative = copy_dir.relative_to(entry_dir).as_posix()
        if copy_dir.is_symlink():
            return [{"path": relative, "link": os.readlink(copy_dir)}]
        return [{"path": relative, "size": copy_dir.stat().st_size}]
    items: list[dict[str, Any]] = []
    pending = [copy_dir]
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as handle:
            children = sorted(handle, key=lambda item: item.name)
        for child in children:
            path = Path(child.path)
            relative = path.relative_to(entry_dir).as_posix()
            if child.is_symlink():
                items.append({"path": relative, "link": os.readlink(path)})
            elif child.is_dir(follow_symlinks=False):
                items.append({"path": relative, "dir": True})
                pending.append(path)
            elif child.is_file(follow_symlinks=False):
                items.append({"path": relative, "size": child.stat().st_size})
    return items


def _entry_from_dir(entry_dir: Path) -> TrashEntry | None:
    """Read one entry directory, or None when it is incomplete or damaged."""
    copy_dir = entry_dir / COPY_DIRNAME
    data = _read_json(entry_dir / META_FILENAME)
    if data is None:
        data = _read_json(entry_dir / INTENT_FILENAME)
    if data is None:
        return None
    kind = str(data.get("kind") or "dir")
    if not _copy_exists(copy_dir, kind):
        return None
    raw_original = data.get("original-path")
    if not raw_original:
        return None
    original = Path(str(raw_original))
    if not original.is_absolute():
        return None
    raw_source = data.get("source-path")
    source = Path(str(raw_source)) if raw_source else None
    snapshots: list[tuple[Path, str]] = []
    raw_snapshots = data.get("config-snapshots")
    if isinstance(raw_snapshots, list):
        for item in raw_snapshots:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("path")
            text = item.get("text")
            if not raw_path or not isinstance(text, str):
                continue
            path = Path(str(raw_path))
            if path.is_absolute():
                snapshots.append((path, text))
    lock_paths: list[Path] = []
    raw_locks = data.get("lock-paths")
    if isinstance(raw_locks, list):
        for item in raw_locks:
            if not item:
                continue
            path = Path(str(item))
            if path.is_absolute():
                lock_paths.append(path)
    return TrashEntry(
        id=str(data.get("id") or entry_dir.name),
        skill_name=str(data.get("skill") or copy_dir.name),
        target_format=str(data.get("target") or "?"),
        original_path=original,
        reason=str(data.get("reason") or ""),
        action=str(data.get("action") or "remove"),
        trashed_at=str(data.get("trashed-at") or ""),
        entry_dir=entry_dir,
        copy_dir=copy_dir,
        source_path=source,
        batch_id=str(data["batch-id"]) if data.get("batch-id") else None,
        config_snapshots=tuple(snapshots),
        lock_paths=tuple(lock_paths),
        kind=kind,
        pinned=bool(data.get("pinned")),
    )


def list_trash() -> list[TrashEntry]:
    """Every complete trash entry, newest first."""
    root = trash_root()
    try:
        candidates = list(root.iterdir())
    except OSError:
        return []
    entries: list[TrashEntry] = []
    for path in candidates:
        if not path.is_dir() or path.name.startswith("."):
            continue
        entry = _entry_from_dir(path)
        if entry is not None:
            entries.append(entry)
    entries.sort(key=lambda entry: (entry.trashed_at, entry.id), reverse=True)
    return entries


@dataclass(frozen=True)
class DamagedEntry:
    """A trash folder that cannot be read as a complete entry."""

    id: str
    entry_dir: Path
    reason: str


def damaged_entry_size(item: DamagedEntry) -> int:
    """Bytes one damaged trash folder holds."""
    return _tree_size(item.entry_dir)


def list_damaged_trash() -> list[DamagedEntry]:
    """Trash folders that are not complete entries, in name order."""
    root = trash_root()
    try:
        candidates = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError:
        return []
    damaged: list[DamagedEntry] = []
    for path in candidates:
        if path.name.startswith(".") or not path.is_dir():
            continue
        if _entry_from_dir(path) is not None:
            continue
        damaged.append(
            DamagedEntry(
                id=path.name,
                entry_dir=path,
                reason="metadata or copy is missing or unreadable",
            )
        )
    return damaged


def remove_damaged_trash(*, dry_run: bool = False) -> list[DamagedEntry]:
    """Remove trash folders that are not complete entries."""
    with exclusive_run(trash_lock_path()):
        damaged = list_damaged_trash()
        if not dry_run:
            for item in damaged:
                _remove_tree(item.entry_dir)
        return damaged


def _entry_time(entry: TrashEntry) -> datetime | None:
    """When an entry was saved, or None when its timestamp cannot be read."""
    try:
        when = datetime.fromisoformat(entry.trashed_at)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when


def _create_entry(
    source_path_in: Path,
    *,
    target_format: object,
    reason: str,
    action: str,
    source_path: Path | None,
    move: bool = False,
    kind: str = "dir",
    config_snapshots: list[tuple[Path, str]] | None = None,
    auto_prune: bool = True,
) -> TrashEntry:
    """Move or copy one skill directory, file, or link into a trash entry."""
    source = Path(source_path_in)
    if kind == "file":
        if not (source.is_file() or source.is_symlink()):
            raise TrashError(f"{source} is not a file")
        original = source.parent.resolve() / source.name
    elif kind == "dir":
        if not source.is_dir():
            raise TrashError(f"{source} is not a skill directory")
        original = source.resolve()
    else:
        raise TrashError(f"unknown trash entry kind: {kind}")
    root = trash_root()
    with exclusive_run(trash_lock_path()):
        root.mkdir(parents=True, exist_ok=True)
        entry_id = _new_id()
        while (root / entry_id).exists():
            entry_id = _new_id()
        entry_dir = root / entry_id
        entry_dir.mkdir()
        copy_dir = entry_dir / COPY_DIRNAME
        # Store absolute paths: a snapshot taken while the config was named by
        # a relative path must still restore from any working directory.
        snapshots = tuple(
            (Path(os.path.abspath(path)), text)
            for path, text in (config_snapshots or ())
        )
        held_locks = _normal_lock_paths(
            (*_current_lock_paths, *_snapshot_lock_paths(snapshots))
        )
        entry = TrashEntry(
            id=entry_id,
            skill_name=source.name,
            target_format=_format_value(target_format),
            original_path=original,
            reason=reason,
            action=action,
            trashed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            entry_dir=entry_dir,
            copy_dir=copy_dir,
            source_path=source_path,
            batch_id=_current_batch,
            config_snapshots=snapshots,
            lock_paths=held_locks,
            kind=kind,
        )
        copied = False
        try:
            # The intent record is durable before the copy moves. If the process
            # stops before the final metadata is written, restore still finds it.
            _write_json_atomic(entry_dir / INTENT_FILENAME, entry.to_dict())
            if kind == "file":
                if source.is_symlink():
                    os.symlink(os.readlink(source), copy_dir)
                else:
                    shutil.copy2(source, copy_dir)
            elif move:
                shutil.move(str(source), str(copy_dir))
            else:
                shutil.copytree(source, copy_dir, symlinks=True)
            copied = True
            data = entry.to_dict()
            data["copy-manifest"] = _copy_manifest(entry_dir, copy_dir, kind)
            _write_meta(entry_dir, data)
        except OSError:
            if not copied:
                _remove_tree(entry_dir)
            raise
        # Keep the trash bounded. The newest entry is kept even when it alone is
        # larger than the cap, so a single large copy is never lost on arrival.
        if auto_prune:
            _auto_prune()
        return entry


def trash_copy(
    skill_dir: Path,
    *,
    target_format: object,
    reason: str,
    action: str,
    source_path: Path | None = None,
    config_snapshots: list[tuple[Path, str]] | None = None,
) -> TrashEntry:
    """Move a skill directory into the trash and return its entry."""
    return _create_entry(
        skill_dir,
        target_format=target_format,
        reason=reason,
        action=action,
        source_path=source_path,
        move=True,
        config_snapshots=config_snapshots,
    )


def snapshot_copy(
    skill_dir: Path,
    *,
    target_format: object,
    reason: str,
    action: str,
    source_path: Path | None = None,
    config_snapshots: list[tuple[Path, str]] | None = None,
    auto_prune: bool = True,
) -> TrashEntry:
    """Copy a skill directory into the trash, leaving the original in place."""
    return _create_entry(
        skill_dir,
        target_format=target_format,
        reason=reason,
        action=action,
        source_path=source_path,
        move=False,
        config_snapshots=config_snapshots,
        auto_prune=auto_prune,
    )


def snapshot_file(
    path: Path,
    *,
    target_format: object = "config",
    reason: str,
    action: str = "restore",
    auto_prune: bool = True,
) -> TrashEntry:
    """Copy one file or symbolic link into the trash, leaving it in place."""
    return _create_entry(
        path,
        target_format=target_format,
        reason=reason,
        action=action,
        source_path=None,
        kind="file",
        auto_prune=auto_prune,
    )


def find_entry(identifier: str) -> TrashEntry:
    """Find one entry by full id, unique id prefix, or unique skill name."""
    entries = list_trash()
    if not entries:
        raise TrashError("Trash is empty.")
    matches = [entry for entry in entries if entry.id == identifier]
    if not matches:
        matches = [entry for entry in entries if entry.id.startswith(identifier)]
    if not matches:
        matches = [entry for entry in entries if entry.skill_name == identifier]
    if not matches:
        raise TrashError(f"No trash entry matches '{identifier}'.")
    if len(matches) > 1:
        ids = ", ".join(entry.id for entry in matches)
        raise TrashError(
            f"'{identifier}' matches more than one trash entry: {ids}. Use the full id."
        )
    return matches[0]


def remove_entry(identifier: str, *, force: bool = False) -> TrashEntry:
    """Remove one trash entry, refusing a protected entry without force."""
    with exclusive_run(trash_lock_path()):
        entry = find_entry(identifier)
        if is_protected_entry(entry) and not force:
            raise TrashError(
                f"Refusing to remove protected trash entry {entry.skill_name} "
                f"({entry.target_format}). Pass --force to remove it."
            )
        _remove_tree(entry.entry_dir)
        return entry


def set_entry_pinned(identifier: str, pinned: bool) -> TrashEntry:
    """Pin or unpin one entry so pruning keeps it or may remove it."""
    with exclusive_run(trash_lock_path()):
        entry = find_entry(identifier)
        data = _read_json(entry.entry_dir / META_FILENAME)
        if data is None:
            data = _read_json(entry.entry_dir / INTENT_FILENAME)
        if data is None:
            raise TrashError(f"Trash entry {entry.id} has no readable metadata.")
        if pinned:
            data["pinned"] = True
        else:
            data.pop("pinned", None)
        _write_meta(entry.entry_dir, data)
        updated = _entry_from_dir(entry.entry_dir)
        if updated is None:
            raise TrashError(f"Trash entry {entry.id} is incomplete.")
        return updated


@dataclass(frozen=True)
class _ConfigWrite:
    """One config file a restore writes, with its previous text for rollback."""

    path: Path
    text: str
    previous: str | None


def _plan_config_writes(entry: TrashEntry, *, force: bool) -> list[_ConfigWrite]:
    """Config snapshots an entry will write, read before anything changes.

    A file that exists gains the profiles and targets the snapshot has and it
    lacks; ``force`` replaces it with the snapshot instead. The current text
    is read now, so a forced restore can save what it replaces and an
    unreadable file stops the restore before any copy moves.
    """
    # Imported here to avoid the config/remote/cache/trash import cycle.
    from skill_bridge.config import merge_config_snapshot_text

    writes: list[_ConfigWrite] = []
    for config_path, text in entry.config_snapshots:
        previous: str | None = None
        if config_path.exists():
            try:
                previous = config_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise TrashError(
                    f"could not read {config_path} before restoring it: {exc}"
                ) from exc
            if not force:
                try:
                    merged = merge_config_snapshot_text(
                        previous, text, base=config_path.parent
                    )
                except (TypeError, ValueError) as exc:
                    raise TrashError(
                        f"could not merge the saved config into {config_path}: {exc}"
                    ) from exc
                if merged is None:
                    continue
                writes.append(
                    _ConfigWrite(path=config_path, text=merged, previous=previous)
                )
                continue
        writes.append(_ConfigWrite(path=config_path, text=text, previous=previous))
    return writes


def _apply_config_writes(writes: list[_ConfigWrite]) -> None:
    """Write config snapshots; restore their old text when one write fails."""
    written: list[_ConfigWrite] = []
    for item in writes:
        try:
            item.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(item.path, item.text)
        except OSError as exc:
            for done in reversed(written):
                try:
                    if done.previous is None:
                        done.path.unlink(missing_ok=True)
                    else:
                        atomic_write_text(done.path, done.previous)
                except OSError:
                    pass
            raise TrashError(f"could not restore {item.path}: {exc}") from exc
        written.append(item)


def _create_restore_staging(destination: Path) -> Path:
    """A folder beside the skills root where a restore stages its copy.

    Beside the root rather than inside it, so a run scanning skills never sees
    a half-restored copy, and on the destination's filesystem so the swap into
    place is a rename. The destination's own folder is the fallback when its
    parent is on another filesystem or cannot be written.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    parent = destination.parent
    for candidate in (parent.parent, parent):
        try:
            if os.stat(candidate).st_dev != os.stat(parent).st_dev:
                continue
            return Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=candidate))
        except OSError:
            continue
    raise OSError(f"could not create a staging folder for {destination}")


@dataclass(frozen=True)
class RestoreOutcome:
    """One entry put back, with the trash entries saving what it replaced."""

    entry: TrashEntry
    path: Path
    replaced: tuple[TrashEntry, ...] = ()


@dataclass(frozen=True)
class RestorePreview:
    """What restoring one entry would do, worked out without changing anything."""

    entry: TrashEntry
    path: Path
    replace: bool = False
    configs: tuple[Path, ...] = ()
    saved: tuple[Path, ...] = ()


def _entry_has_copy(entry: TrashEntry) -> bool:
    """Whether the entry still holds the copy (or file) it can restore."""
    return _copy_exists(entry.copy_dir, entry.kind)


def _copy_into_staging(copy_from: Path, staged: Path, *, kind: str) -> None:
    """Put the trashed copy (or file or link) inside the staging folder."""
    if kind == "file":
        if copy_from.is_symlink():
            os.symlink(os.readlink(copy_from), staged)
        else:
            shutil.copy2(copy_from, staged)
        return
    shutil.copytree(copy_from, staged, symlinks=True)


class _RestoreSwap:
    """The staged copy and the old destination of one restore, with rollback."""

    def __init__(self, staging: Path, entry: TrashEntry, destination: Path) -> None:
        self.staging = staging
        self.entry = entry
        self.destination = destination
        self.staged = staging / "copy"
        self.previous = staging / "previous"
        self.moved_old = False
        self.swapped = False

    def swap_into_place(self, *, exists: bool) -> None:
        """Stage the trashed copy, then move it onto the destination."""
        _copy_into_staging(self.entry.copy_dir, self.staged, kind=self.entry.kind)
        if exists:
            os.replace(self.destination, self.previous)
            self.moved_old = True
        os.replace(self.staged, self.destination)
        self.swapped = True

    def rollback(self) -> bool:
        """Undo a completed swap; False means the staging folder keeps a copy."""
        try:
            if self.swapped:
                os.replace(self.destination, self.staged)
                self.swapped = False
            if self.moved_old:
                os.replace(self.previous, self.destination)
                self.moved_old = False
        except OSError:
            return False
        return True


def _replacement_entries(
    entry: TrashEntry,
    destination: Path,
    *,
    exists: bool,
    force: bool,
    old_configs: list[tuple[Path, str]],
) -> list[TrashEntry]:
    """Keep what a forced restore replaces in the trash before it changes."""
    saved: list[TrashEntry] = []
    reason = f"replaced by restoring {entry.id}"
    destination_is_dir = destination.is_dir() and not destination.is_symlink()
    try:
        if exists and force:
            if destination_is_dir:
                saved.append(
                    snapshot_copy(
                        destination,
                        target_format=entry.target_format,
                        reason=reason,
                        action="restore",
                        config_snapshots=old_configs,
                        auto_prune=False,
                    )
                )
            else:
                saved.append(
                    snapshot_file(
                        destination,
                        target_format=entry.target_format,
                        reason=reason,
                        action="restore",
                        auto_prune=False,
                    )
                )
        if old_configs and not (exists and force and destination_is_dir):
            for config_path, _text in old_configs:
                saved.append(
                    snapshot_file(
                        config_path,
                        target_format="config",
                        reason=f"config {reason}",
                        action="restore",
                        auto_prune=False,
                    )
                )
    except (OSError, TrashError):
        for item in saved:
            _remove_tree(item.entry_dir)
        raise
    return saved


def _same_path(first: Path, second: Path) -> bool:
    """True when two paths name the same location after normalization."""
    return os.path.normcase(os.path.abspath(first)) == os.path.normcase(
        os.path.abspath(second)
    )


def _restore_entry_outcome(
    entry: TrashEntry,
    *,
    force: bool,
    auto_prune: bool,
    destination: Path | None = None,
) -> RestoreOutcome:
    if not _entry_has_copy(entry):
        raise TrashError(f"Trash entry {entry.id} has no copy to restore.")
    original = Path(entry.original_path)
    destination = original if destination is None else destination
    restore_to_original = _same_path(destination, original)
    with exclusive_run(trash_lock_path()), trash_batch():
        exists = destination.exists() or destination.is_symlink()
        if exists and not force:
            raise TrashError(
                f"{destination} already exists; use --force to replace it."
            )
        writes = _plan_config_writes(entry, force=force) if restore_to_original else []
        old_configs = [
            (item.path, item.previous)
            for item in writes
            if force and item.previous is not None
        ]
        try:
            replacements = _replacement_entries(
                entry,
                destination,
                exists=exists,
                force=force,
                old_configs=old_configs,
            )
        except (OSError, TrashError) as exc:
            raise TrashError(
                f"could not save {destination} to the trash before replacing it: {exc}"
            ) from exc
        swap: _RestoreSwap | None = None
        try:
            staging = _create_restore_staging(destination)
            swap = _RestoreSwap(staging, entry, destination)
            swap.swap_into_place(exists=exists)
            _apply_config_writes(writes)
        except (OSError, shutil.Error, TrashError) as exc:
            rollback_ok = swap.rollback() if swap is not None else True
            if swap is not None and rollback_ok:
                _remove_tree(swap.staging)
            if rollback_ok:
                for saved in replacements:
                    _remove_tree(saved.entry_dir)
            detail = (
                f" (the copy moved aside is kept in {swap.staging})"
                if swap is not None and not rollback_ok
                else ""
            )
            raise TrashError(
                f"could not restore {entry.skill_name} to {destination}: {exc}{detail}"
            ) from exc
        _remove_tree(swap.staging)
        _remove_tree(entry.entry_dir)
        if auto_prune:
            _auto_prune()
        return RestoreOutcome(
            entry=entry, path=destination, replaced=tuple(replacements)
        )


def _entry_lock_paths(entry: TrashEntry) -> tuple[Path, ...]:
    """Profile locks that govern the destination and configs of one entry."""
    paths = [*entry.lock_paths, *_snapshot_lock_paths(entry.config_snapshots)]
    if entry.kind == "file" and entry.target_format == "config":
        paths.append(lock_path(entry.original_path))
    return tuple(paths)


@contextmanager
def _restore_locks(
    entries: Iterable[TrashEntry], *, wait: float = DEFAULT_LOCK_WAIT
) -> Iterator[tuple[Path, ...]]:
    """Hold every profile lock a restore writes under, before the trash lock.

    Sync and watch take the profile lock first and the trash lock second, so
    restore takes them in that order too. A lock shared by several entries is
    taken once, in a stable order.
    """
    paths = [path for entry in entries for path in _entry_lock_paths(entry)]
    with exclusive_locks(paths, wait=wait) as ordered:
        yield ordered


def restore_entry_outcome(
    entry: TrashEntry,
    *,
    force: bool = False,
    lock_wait: float = DEFAULT_LOCK_WAIT,
    destination: Path | None = None,
) -> RestoreOutcome:
    """Restore one entry and return it with the entries that saved replacements.

    ``destination`` puts the copy at another path. That path gets no config
    changes, because the saved config files belong to the original location.
    """
    with (
        _restore_locks([entry], wait=lock_wait) as locks,
        exclusive_run(trash_lock_path()),
        trash_batch(lock_paths=locks),
    ):
        _check_restore_entries([entry])
        return _restore_entry_outcome(
            entry, force=force, auto_prune=True, destination=destination
        )


def restore_entry(
    entry: TrashEntry,
    *,
    force: bool = False,
    lock_wait: float = DEFAULT_LOCK_WAIT,
    destination: Path | None = None,
) -> Path:
    """Put one trashed copy back at its original path.

    ``force`` replaces a copy, file or link already at the destination. That
    item is saved in the trash first, like every other overwrite, so a forced
    restore can itself be undone; a config file the restore replaces is saved
    too. The restored copy is staged beside the skills folder and swapped in
    with renames, so a failed restore leaves the destination as it was. The
    restore waits for the profile lock that sync and watch hold, so neither
    can write the same destination while the restore runs. ``destination``
    restores the copy at another path instead.
    """
    return restore_entry_outcome(
        entry, force=force, lock_wait=lock_wait, destination=destination
    ).path


def empty_trash(*, dry_run: bool = False) -> list[TrashEntry]:
    """Remove every entry from the trash, including incomplete ones."""
    with exclusive_run(trash_lock_path()):
        entries = list_trash()
        if dry_run:
            return entries
        root = trash_root()
        try:
            children = list(root.iterdir())
        except OSError:
            return []
        for child in children:
            try:
                if child.is_dir() and not child.is_symlink():
                    _remove_tree(child)
                else:
                    child.unlink()
            except OSError:
                pass
        return entries


def _holds_hand_written_skill(entry: TrashEntry) -> bool:
    """True when a skill copy has no skill-bridge provenance marker."""
    return entry.kind == "dir" and not is_bridge_generated(entry.copy_dir)


def _holds_config_snapshot(entry: TrashEntry) -> bool:
    """True when an entry saves config text or a config file."""
    if entry.config_snapshots:
        return True
    return entry.kind == "file" and entry.target_format == "config"


def is_protected_entry(entry: TrashEntry) -> bool:
    """True when pruning keeps the entry because it was pinned or holds a
    hand-written skill or a config snapshot."""
    return (
        entry.pinned
        or _holds_hand_written_skill(entry)
        or _holds_config_snapshot(entry)
    )


def prune_trash(
    *,
    max_bytes: int | None = None,
    max_entries: int | None = None,
    older_than: timedelta | None = None,
    dry_run: bool = False,
    keep_newest: bool = False,
    allow_protected: bool = True,
) -> list[TrashEntry]:
    """Remove old, extra or oversized entries until the trash fits.

    With ``keep_newest`` (automatic pruning), the newest entry and entries that
    were pinned or hold a hand-written skill or a config snapshot are kept, even
    when over a limit. An explicit prune can remove them, but with
    ``allow_protected`` off it raises ``TrashError`` instead of removing one.
    """
    limit = trash_max_bytes() if max_bytes is None else max_bytes
    if limit < 0:
        raise ValueError("trash size limit cannot be negative")
    if max_entries is not None and max_entries < 0:
        raise ValueError("trash entry limit cannot be negative")
    with exclusive_run(trash_lock_path()):
        entries = list_trash()
        sizes = {entry.id: trash_entry_size(entry) for entry in entries}
        newest_id = entries[0].id if entries else None
        protected_ids = (
            {entry.id for entry in entries if is_protected_entry(entry)}
            if keep_newest
            else set()
        )
        removed_ids: set[str] = set()

        if older_than is not None:
            cutoff = datetime.now(timezone.utc) - older_than
            for entry in entries:
                if keep_newest and (entry.id == newest_id or entry.id in protected_ids):
                    continue
                when = _entry_time(entry)
                if when is not None and when < cutoff:
                    removed_ids.add(entry.id)

        remaining = [entry for entry in entries if entry.id not in removed_ids]
        if max_entries is not None:
            keep_count = max_entries
            if keep_newest and keep_count == 0:
                keep_count = 1
            for entry in remaining[keep_count:]:
                if entry.id in protected_ids:
                    continue
                removed_ids.add(entry.id)

        remaining = [entry for entry in entries if entry.id not in removed_ids]
        total = sum(sizes[entry.id] for entry in remaining)
        for entry in sorted(remaining, key=lambda row: (row.trashed_at, row.id)):
            if total <= limit:
                break
            if keep_newest and entry.id == newest_id:
                break
            if entry.id in protected_ids:
                continue
            removed_ids.add(entry.id)
            total -= sizes[entry.id]

        removed = [
            entry
            for entry in sorted(entries, key=lambda row: (row.trashed_at, row.id))
            if entry.id in removed_ids
        ]
        blocked = [entry for entry in removed if is_protected_entry(entry)]
        if blocked and not allow_protected:
            names = ", ".join(
                f"{entry.skill_name} ({entry.target_format})" for entry in blocked
            )
            raise TrashError(
                f"Refusing to remove protected trash entries: {names}. "
                "Pass --force to remove them."
            )
        if not dry_run:
            for entry in removed:
                _remove_tree(entry.entry_dir)
        return removed


def _auto_prune() -> None:
    """Enforce the automatic trash limits after a new entry arrived."""
    prune_trash(
        max_bytes=trash_max_bytes(),
        max_entries=trash_max_entries(),
        older_than=trash_max_age(),
        keep_newest=True,
    )


def restore_entries_outcomes(
    entries: list[TrashEntry],
    *,
    force: bool = False,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> list[RestoreOutcome]:
    """Restore several entries, checking every destination before moving one."""
    if not entries:
        return []
    with (
        _restore_locks(entries, wait=lock_wait) as locks,
        exclusive_run(trash_lock_path()),
        trash_batch(lock_paths=locks),
    ):
        _check_restore_entries(entries)
        for entry in entries:
            destination = Path(entry.original_path)
            if (destination.exists() or destination.is_symlink()) and not force:
                raise TrashError(
                    f"{destination} already exists; use --force to replace it."
                )
            # Fail before moving any copy when a later config merge cannot run.
            _plan_config_writes(entry, force=force)
        outcomes: list[RestoreOutcome] = []
        for entry in entries:
            try:
                outcomes.append(
                    _restore_entry_outcome(entry, force=force, auto_prune=False)
                )
            except TrashError as exc:
                if not outcomes:
                    raise
                done = ", ".join(outcome.entry.id for outcome in outcomes)
                raise TrashError(
                    f"{exc} Already restored: {done}. "
                    "The remaining copies were not restored."
                ) from exc
        # Only once every restore is done: pruning while another selected
        # entry is still waiting could delete the copy it is about to put back.
        _auto_prune()
        return outcomes


def restore_entries(
    entries: list[TrashEntry],
    *,
    force: bool = False,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> list[Path]:
    """Restore several entries, checking every destination before moving one."""
    return [
        outcome.path
        for outcome in restore_entries_outcomes(
            entries, force=force, lock_wait=lock_wait
        )
    ]


_READ_CHUNK = 1024 * 1024


def _read_copy_file(path: Path) -> None:
    """Read a saved file from start to end so a damaged file stops a restore."""
    with path.open("rb") as handle:
        while handle.read(_READ_CHUNK):
            pass


def _unreadable_copy_message(entry: TrashEntry, path: Path, exc: OSError) -> str:
    return (
        f"Trash entry {entry.id} is incomplete or unreadable: "
        f"could not read {path}: {exc}"
    )


def _read_copy_manifest(entry: TrashEntry) -> list[dict[str, Any]] | None:
    """The saved copy manifest from the entry's final metadata, if any."""
    data = _read_json(entry.entry_dir / META_FILENAME)
    if data is None:
        return None
    raw = data.get("copy-manifest")
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise TrashError(
            f"Trash entry {entry.id} is incomplete or unreadable: "
            "its saved copy list is damaged."
        )
    return raw


def _check_copy_manifest(entry: TrashEntry) -> None:
    """Refuse a copy that no longer matches the files saved with its entry."""
    manifest = _read_copy_manifest(entry)
    if manifest is None:
        return
    for item in manifest:
        relative = item.get("path")
        if not isinstance(relative, str) or not relative:
            raise TrashError(
                f"Trash entry {entry.id} is incomplete or unreadable: "
                "its saved copy list is damaged."
            )
        parts = Path(relative)
        if parts.is_absolute() or ".." in parts.parts:
            raise TrashError(
                f"Trash entry {entry.id} is incomplete or unreadable: "
                f"the saved path {relative} is not inside the trash entry."
            )
        path = entry.entry_dir / parts
        try:
            if "link" in item:
                ok = path.is_symlink() and os.readlink(path) == item["link"]
            elif "size" in item:
                ok = (
                    not path.is_symlink()
                    and path.is_file()
                    and path.stat().st_size == item["size"]
                )
            elif item.get("dir") is True:
                ok = path.is_dir() and not path.is_symlink()
            else:
                ok = False
        except OSError as exc:
            raise TrashError(_unreadable_copy_message(entry, path, exc)) from exc
        if not ok:
            raise TrashError(
                f"Trash entry {entry.id} is incomplete or unreadable: "
                f"{path} does not match the saved copy."
            )


def _check_copy_tree(entry: TrashEntry) -> None:
    """Read every folder, file and link inside a saved directory copy."""
    pending = [entry.copy_dir]
    while pending:
        folder = pending.pop()
        try:
            with os.scandir(folder) as handle:
                children = list(handle)
        except OSError as exc:
            raise TrashError(_unreadable_copy_message(entry, folder, exc)) from exc
        for item in children:
            path = Path(item.path)
            try:
                if item.is_symlink():
                    os.readlink(path)
                elif item.is_dir(follow_symlinks=False):
                    pending.append(path)
                elif item.is_file(follow_symlinks=False):
                    _read_copy_file(path)
                else:
                    raise TrashError(
                        f"Trash entry {entry.id} is incomplete or unreadable: "
                        f"{path} is not a file, folder or link."
                    )
            except OSError as exc:
                raise TrashError(_unreadable_copy_message(entry, path, exc)) from exc


def _check_entry_copy(entry: TrashEntry) -> None:
    """Refuse a saved copy that is missing, incomplete or unreadable."""
    if not _entry_has_copy(entry):
        raise TrashError(f"Trash entry {entry.id} has no copy to restore.")
    copy_dir = entry.copy_dir
    if entry.kind == "dir":
        if not copy_dir.is_dir() or copy_dir.is_symlink():
            raise TrashError(f"Trash entry {entry.id} has no complete copy to restore.")
        _check_copy_manifest(entry)
        _check_copy_tree(entry)
        return
    if entry.kind == "file":
        try:
            if copy_dir.is_symlink():
                os.readlink(copy_dir)
            else:
                _read_copy_file(copy_dir)
        except OSError as exc:
            raise TrashError(_unreadable_copy_message(entry, copy_dir, exc)) from exc
        _check_copy_manifest(entry)
        return
    raise TrashError(f"Trash entry {entry.id} has no complete copy to restore.")


@dataclass(frozen=True)
class VerifyProblem:
    """One trash entry or folder that failed the verify check."""

    id: str
    skill_name: str
    message: str


def verify_trash() -> tuple[int, list[VerifyProblem]]:
    """Check every trash entry and return the entries checked and the problems."""
    with exclusive_run(trash_lock_path()):
        entries = list_trash()
        problems: list[VerifyProblem] = []
        for entry in entries:
            try:
                _check_entry_copy(entry)
            except TrashError as exc:
                problems.append(VerifyProblem(entry.id, entry.skill_name, str(exc)))
        for damaged in list_damaged_trash():
            problems.append(
                VerifyProblem(
                    damaged.id,
                    damaged.id,
                    f"damaged trash entry: {damaged.reason}",
                )
            )
        return len(entries), problems


def _check_restore_entries(entries: Iterable[TrashEntry]) -> None:
    """Refuse copies that are damaged or that share one destination."""
    seen: set[str] = set()
    for entry in entries:
        _check_entry_copy(entry)
        destination = Path(entry.original_path)
        key = os.path.normcase(os.path.abspath(destination))
        if key in seen:
            raise TrashError(
                f"More than one trash entry restores to {destination}; "
                "restore them one at a time."
            )
        seen.add(key)


def _preview_entry(
    entry: TrashEntry, *, force: bool, destination: Path | None = None
) -> RestorePreview:
    """Describe one checked restore without changing disk or trash."""
    original = Path(entry.original_path)
    target = original if destination is None else destination
    restore_to_original = _same_path(target, original)
    exists = target.exists() or target.is_symlink()
    if exists and not force:
        raise TrashError(f"{target} already exists; use --force to replace it.")
    writes = _plan_config_writes(entry, force=force) if restore_to_original else []
    replace = exists and force
    saved: list[Path] = [target] if replace else []
    if force:
        saved.extend(item.path for item in writes if item.previous is not None)
    return RestorePreview(
        entry=entry,
        path=target,
        replace=replace,
        configs=tuple(item.path for item in writes),
        saved=tuple(saved),
    )


def preview_restore_entries(
    entries: list[TrashEntry],
    *,
    force: bool = False,
    lock_wait: float = DEFAULT_LOCK_WAIT,
    destination: Path | None = None,
) -> list[RestorePreview]:
    """Check and describe what restoring entries would do, changing nothing."""
    if not entries:
        return []
    if destination is not None and len(entries) != 1:
        raise TrashError("Restoring to another path needs exactly one entry.")
    with (
        _restore_locks(entries, wait=lock_wait),
        exclusive_run(trash_lock_path()),
    ):
        _check_restore_entries(entries)
        return [
            _preview_entry(entry, force=force, destination=destination)
            for entry in entries
        ]


def _last_restore_entries() -> list[TrashEntry]:
    """The newest entry, or every entry in the newest batch."""
    with exclusive_run(trash_lock_path()):
        entries = list_trash()
        if not entries:
            raise TrashError("Trash is empty.")
        newest = entries[0]
        if newest.batch_id:
            return [entry for entry in entries if entry.batch_id == newest.batch_id]
        return [newest]


def preview_undo_last(
    *, force: bool = False, lock_wait: float = DEFAULT_LOCK_WAIT
) -> list[RestorePreview]:
    """Describe what restoring the newest entry or batch would do."""
    return preview_restore_entries(
        _last_restore_entries(), force=force, lock_wait=lock_wait
    )


def undo_last_outcomes(
    *, force: bool = False, dry_run: bool = False, lock_wait: float = DEFAULT_LOCK_WAIT
) -> list[RestoreOutcome]:
    """Restore the newest entry or batch, with the entries that saved what it replaced."""
    selected = _last_restore_entries()
    if dry_run:
        return [
            RestoreOutcome(entry=preview.entry, path=preview.path)
            for preview in preview_restore_entries(
                selected, force=force, lock_wait=lock_wait
            )
        ]
    return restore_entries_outcomes(selected, force=force, lock_wait=lock_wait)


def undo_last(
    *, force: bool = False, dry_run: bool = False, lock_wait: float = DEFAULT_LOCK_WAIT
) -> list[TrashEntry]:
    """Restore the newest entry, or every entry from the newest batch."""
    return [
        outcome.entry
        for outcome in undo_last_outcomes(
            force=force, dry_run=dry_run, lock_wait=lock_wait
        )
    ]
