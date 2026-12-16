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
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from skill_bridge.cache import cache_root

#: Overrides where trash entries live. Tests point it at a temporary directory.
TRASH_ENV = "SKILL_BRIDGE_TRASH_DIR"

#: Directory under the cache root that holds trash entries.
TRASH_DIR = "trash"

META_FILENAME = "meta.json"
COPY_DIRNAME = "copy"


class TrashError(RuntimeError):
    """A trash entry cannot be found, read, or restored."""


def trash_root() -> Path:
    """The directory trash entries live in."""
    override = os.environ.get(TRASH_ENV)
    if override:
        return Path(override).expanduser()
    return cache_root() / TRASH_DIR


@dataclass(frozen=True)
class TrashEntry:
    """One copy kept in the trash, with where it came from."""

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
        return data


def _format_value(value: object) -> str:
    """A harness format as its string id, whether enum or plain text."""
    return str(getattr(value, "value", value))


def _new_id() -> str:
    """A sortable, unique entry id: UTC timestamp plus a short random suffix."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


def _write_meta(entry_dir: Path, data: dict[str, Any]) -> None:
    (entry_dir / META_FILENAME).write_text(
        json.dumps(data, indent=2) + "\n", encoding="utf-8"
    )


def _entry_from_dir(entry_dir: Path) -> TrashEntry | None:
    """Read one entry directory, or None when it is incomplete or damaged."""
    meta_path = entry_dir / META_FILENAME
    copy_dir = entry_dir / COPY_DIRNAME
    if not meta_path.is_file() or not copy_dir.is_dir():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw_original = data.get("original-path")
    if not raw_original:
        return None
    original = Path(str(raw_original))
    if not original.is_absolute():
        return None
    raw_source = data.get("source-path")
    source = Path(str(raw_source)) if raw_source else None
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


def _create_entry(
    skill_dir: Path,
    *,
    target_format: object,
    reason: str,
    action: str,
    source_path: Path | None,
    move: bool,
) -> TrashEntry:
    """Move or copy one skill directory into a new trash entry."""
    source = Path(skill_dir)
    if not source.is_dir():
        raise TrashError(f"{source} is not a skill directory")
    root = trash_root()
    root.mkdir(parents=True, exist_ok=True)
    entry_id = _new_id()
    while (root / entry_id).exists():
        entry_id = _new_id()
    entry_dir = root / entry_id
    entry_dir.mkdir()
    copy_dir = entry_dir / COPY_DIRNAME
    entry = TrashEntry(
        id=entry_id,
        skill_name=source.name,
        target_format=_format_value(target_format),
        original_path=source.resolve(),
        reason=reason,
        action=action,
        trashed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        entry_dir=entry_dir,
        copy_dir=copy_dir,
        source_path=source_path,
    )
    try:
        if move:
            shutil.move(str(source), str(copy_dir))
        else:
            shutil.copytree(source, copy_dir, symlinks=True)
        _write_meta(entry_dir, entry.to_dict())
    except OSError:
        # A move that succeeded before the metadata failed must not leave the
        # copy stranded in a half-made entry.
        if move and copy_dir.exists() and not source.exists():
            try:
                shutil.move(str(copy_dir), str(source))
            except OSError:
                pass
        shutil.rmtree(entry_dir, ignore_errors=True)
        raise
    return entry


def trash_copy(
    skill_dir: Path,
    *,
    target_format: object,
    reason: str,
    action: str,
    source_path: Path | None = None,
) -> TrashEntry:
    """Move a skill directory into the trash and return its entry."""
    return _create_entry(
        skill_dir,
        target_format=target_format,
        reason=reason,
        action=action,
        source_path=source_path,
        move=True,
    )


def snapshot_copy(
    skill_dir: Path,
    *,
    target_format: object,
    reason: str,
    action: str,
    source_path: Path | None = None,
) -> TrashEntry:
    """Copy a skill directory into the trash, leaving the original in place."""
    return _create_entry(
        skill_dir,
        target_format=target_format,
        reason=reason,
        action=action,
        source_path=source_path,
        move=False,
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


def restore_entry(entry: TrashEntry, *, force: bool = False) -> Path:
    """Put one trashed copy back at its original path."""
    if not entry.copy_dir.is_dir():
        raise TrashError(f"Trash entry {entry.id} has no copy to restore.")
    destination = Path(entry.original_path)
    try:
        if destination.exists() or destination.is_symlink():
            if not force:
                raise TrashError(
                    f"{destination} already exists; use --force to replace it."
                )
            if destination.is_dir() and not destination.is_symlink():
                shutil.rmtree(destination)
            else:
                destination.unlink()
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(entry.copy_dir), str(destination))
        shutil.rmtree(entry.entry_dir, ignore_errors=True)
    except OSError as exc:
        raise TrashError(
            f"could not restore {entry.skill_name} to {destination}: {exc}"
        ) from exc
    return destination


def restore_entries(entries: list[TrashEntry], *, force: bool = False) -> list[Path]:
    """Restore several entries, checking every destination before moving one."""
    seen: set[str] = set()
    for entry in entries:
        if not entry.copy_dir.is_dir():
            raise TrashError(f"Trash entry {entry.id} has no copy to restore.")
        destination = Path(entry.original_path)
        key = os.path.normcase(os.path.abspath(destination))
        if key in seen:
            raise TrashError(
                f"More than one trash entry restores to {destination}; "
                "restore them one at a time."
            )
        seen.add(key)
    for entry in entries:
        destination = Path(entry.original_path)
        if (destination.exists() or destination.is_symlink()) and not force:
            raise TrashError(
                f"{destination} already exists; use --force to replace it."
            )
    return [restore_entry(entry, force=force) for entry in entries]
