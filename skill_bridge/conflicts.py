"""Unresolved merge conflict markers in a skill copy.

`sync --merge` writes both sides between git's markers where two harnesses
disagreed, and then fingerprints the copy as written. Nothing removes those
markers but a person, and until they do the copy must not travel: converting it
into another harness would copy one unresolved conflict everywhere.

Both `doctor` and `sync` read markers through this module, so the scan they
agree on is one definition. A whole ``<<<<<<<`` / ``=======`` / ``>>>>>>>`` run
in that order, outside a fenced code block, is what counts: a skill that merely
documents the markers in an example is prose, not a merge somebody has to
finish.

The `conflicts` command also uses this module to list conflicted copies, show
which harnesses disagree in each file, and write a chosen result back: one
harness's side, both sides, or a copy whose markers a person removed by hand.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from skill_bridge.config import SkillLocation
from skill_bridge.models import AgentFormat
from skill_bridge.parser import find_skills
from skill_bridge.provenance import (
    bless_marker,
    is_bridge_generated,
    read_marker,
    tree_files,
    tree_hash,
)
from skill_bridge.prune import recorded_source
from skill_bridge.trash import TrashError, snapshot_copy, trash_batch

#: git's markers as `merge_trees` writes them: the opener and closer carry the
#: side they come from, and the middle line is bare.
CONFLICT_OPEN = b"<<<<<<< "
CONFLICT_MIDDLE = b"======="
CONFLICT_CLOSE = b">>>>>>> "


def conflict_files(skill_dir: Path) -> list[tuple[str, int]]:
    """Files in a copy that still carry markers, with the first marker's line."""
    files = tree_files(skill_dir) or {}
    found: list[tuple[str, int]] = []
    for name, data in files.items():
        if b"\0" in data:
            continue  # binary: nothing to resolve in it
        opener = separator = None
        fenced = False
        for number, line in enumerate(data.splitlines(), start=1):
            if line.lstrip().startswith((b"```", b"~~~")):
                fenced = not fenced
                continue
            if fenced:
                continue
            if opener is None:
                if line.startswith(CONFLICT_OPEN):
                    opener = number
            elif separator is None:
                if line.rstrip() == CONFLICT_MIDDLE:
                    separator = number
            elif line.startswith(CONFLICT_CLOSE):
                found.append((name, opener))
                break
    return found


def describe_conflicts(found: list[tuple[str, int]]) -> str:
    """``SKILL.md (line 4), notes.md (line 9)`` for a list of marker sites."""
    return ", ".join(f"{name} (line {line})" for name, line in found)


@dataclass
class ConflictBlock:
    """One ``<<<<<<<`` block, with its two labelled sides."""

    ours_label: str
    theirs_label: str
    line: int
    ours: list = field(default_factory=list)
    theirs: list = field(default_factory=list)
    side: str = "ours"


def parse_conflicts(data: bytes) -> list | None:
    """Split a text file into normal bytes and conflict blocks, or None.

    Nested blocks are kept: merging a third harness can write a block whose
    side already holds one. Markers inside a fenced code block are prose and
    stay ordinary lines. None means the file is not text, or a marker block
    never closed, so it cannot be resolved safely.
    """
    if b"\0" in data:
        return None
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    root: list = []
    stack: list[ConflictBlock] = []
    target = root
    fenced = False
    for number, raw in enumerate(data.splitlines(keepends=True), start=1):
        bare = raw.rstrip(b"\r\n")
        if bare.lstrip().startswith((b"```", b"~~~")):
            fenced = not fenced
            target.append(raw)
            continue
        if not fenced:
            if bare.startswith(CONFLICT_OPEN):
                block = ConflictBlock(
                    ours_label=bare[len(CONFLICT_OPEN) :].decode("utf-8").strip(),
                    theirs_label="",
                    line=number,
                )
                target.append(block)
                stack.append(block)
                target = block.ours
                continue
            if stack and stack[-1].side == "ours" and bare.rstrip() == CONFLICT_MIDDLE:
                stack[-1].side = "theirs"
                target = stack[-1].theirs
                continue
            if stack and stack[-1].side == "theirs" and bare.startswith(CONFLICT_CLOSE):
                stack[-1].theirs_label = (
                    bare[len(CONFLICT_CLOSE) :].decode("utf-8").strip()
                )
                stack.pop()
                if stack:
                    parent = stack[-1]
                    target = parent.theirs if parent.side == "theirs" else parent.ours
                else:
                    target = root
                continue
        target.append(raw)
    if stack:
        return None
    return root


def _walk_blocks(segments: list):
    """Every conflict block in ``segments``, outer before inner."""
    for item in segments:
        if isinstance(item, ConflictBlock):
            yield item
            yield from _walk_blocks(item.ours)
            yield from _walk_blocks(item.theirs)


@dataclass(frozen=True)
class ConflictFile:
    """One file inside a conflicted copy and the harnesses that disagree."""

    name: str
    line: int
    #: One ``(ours, theirs)`` label pair per marker block, in file order.
    sides: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ConflictedCopy:
    """A generated copy that still holds merge conflict markers."""

    skill_name: str
    target_format: AgentFormat
    skill_dir: Path
    files: tuple[ConflictFile, ...]

    @property
    def harnesses(self) -> tuple[str, ...]:
        """The harness names on either side of any conflict in this copy."""
        seen: list[str] = []
        for pair in self.files:
            for label in (label for side in pair.sides for label in side):
                if label and label not in seen:
                    seen.append(label)
        return tuple(seen)


@dataclass(frozen=True)
class PendingAccept:
    """A merge-written copy whose markers were removed by hand."""

    skill_name: str
    target_format: AgentFormat
    skill_dir: Path


def inspect_copy(skill_dir: Path) -> list[ConflictFile]:
    """The conflicted files in one copy, in path order."""
    files = tree_files(skill_dir) or {}
    found: list[ConflictFile] = []
    for name in sorted(files):
        segments = parse_conflicts(files[name])
        if segments is None:
            continue
        blocks = list(_walk_blocks(segments))
        if not blocks:
            continue
        pairs: list[tuple[str, str]] = []
        for block in blocks:
            pair = (block.ours_label, block.theirs_label)
            if pair not in pairs:
                pairs.append(pair)
        found.append(ConflictFile(name=name, line=blocks[0].line, sides=tuple(pairs)))
    return found


def find_conflicts(
    locations: list[SkillLocation], *, skill_name: str | None = None
) -> list[ConflictedCopy]:
    """Every generated copy under ``locations`` that still has markers."""
    seen: set[str] = set()
    found: list[ConflictedCopy] = []
    for location in locations:
        root = Path(location.path)
        if not root.is_dir():
            continue
        for skill_dir in find_skills(root):
            if skill_name is not None and skill_dir.name != skill_name:
                continue
            real = os.path.realpath(skill_dir)
            if real in seen:
                continue
            seen.add(real)
            if not is_bridge_generated(skill_dir):
                continue
            files = inspect_copy(skill_dir)
            if files:
                found.append(
                    ConflictedCopy(
                        skill_name=skill_dir.name,
                        target_format=location.format,
                        skill_dir=skill_dir,
                        files=tuple(files),
                    )
                )
    return found


def find_pending_accepts(
    locations: list[SkillLocation], *, skill_name: str | None = None
) -> list[PendingAccept]:
    """Merge-written copies whose markers are gone but are not accepted yet."""
    seen: set[str] = set()
    found: list[PendingAccept] = []
    for location in locations:
        root = Path(location.path)
        if not root.is_dir():
            continue
        for skill_dir in find_skills(root):
            if skill_name is not None and skill_dir.name != skill_name:
                continue
            real = os.path.realpath(skill_dir)
            if real in seen:
                continue
            seen.add(real)
            if not is_bridge_generated(skill_dir):
                continue
            marker = read_marker(skill_dir)
            if not marker.get("local-changes") or marker.get("accepted-at"):
                continue
            if conflict_files(skill_dir):
                continue
            try:
                current = tree_hash(skill_dir)
            except OSError:
                continue
            if marker.get("output-sha") == current:
                continue
            found.append(
                PendingAccept(
                    skill_name=skill_dir.name,
                    target_format=location.format,
                    skill_dir=skill_dir,
                )
            )
    return found


class ConflictResolutionError(ValueError):
    """A conflict cannot be resolved with the choice that was given."""


def _labels_in(segments: list) -> set[str]:
    labels: set[str] = set()
    for block in _walk_blocks(segments):
        if block.ours_label:
            labels.add(block.ours_label)
        if block.theirs_label:
            labels.add(block.theirs_label)
    return labels


def _choose_side(block: ConflictBlock, harness: str) -> list:
    """The side of ``block`` that belongs to ``harness``.

    The direct label wins. When the harness is only inside a nested block on
    one side, that side is the one to keep: it is where the harness's edit
    lives.
    """
    if block.ours_label == harness and block.theirs_label != harness:
        return block.ours
    if block.theirs_label == harness and block.ours_label != harness:
        return block.theirs
    if block.ours_label == harness and block.theirs_label == harness:
        return block.ours
    ours_has = harness in _labels_in(block.ours)
    theirs_has = harness in _labels_in(block.theirs)
    if ours_has and not theirs_has:
        return block.ours
    if theirs_has and not ours_has:
        return block.theirs
    raise ConflictResolutionError(
        f"'{harness}' is not one of the sides "
        f"({block.ours_label} vs {block.theirs_label})"
    )


def _join(left: list, right: list) -> list:
    """Concatenate two resolved sides, keeping them on separate lines."""
    if not left:
        return list(right)
    if not right:
        return list(left)
    joined = list(left)
    if not joined[-1].endswith((b"\n", b"\r")) and not right[0].startswith(
        (b"\n", b"\r")
    ):
        joined.append(b"\n")
    joined.extend(right)
    return joined


def _resolve_segments(segments: list, *, keep: str | None) -> list:
    resolved: list = []
    for item in segments:
        if isinstance(item, bytes):
            resolved.append(item)
            continue
        if keep is not None:
            chosen = _choose_side(item, keep)
            resolved.extend(_resolve_segments(chosen, keep=keep))
        else:
            left = _resolve_segments(item.ours, keep=None)
            right = _resolve_segments(item.theirs, keep=None)
            resolved.extend(_join(left, right))
    return resolved


def resolve_text(
    data: bytes, *, keep: str | None = None, keep_merge: bool = False
) -> bytes:
    """Remove conflict markers from one file.

    ``keep`` keeps that harness's side of every block. ``keep_merge`` keeps
    both sides in order, first the opening side then the closing side.
    """
    if keep is None and not keep_merge:
        raise ValueError("Choose a harness to keep, or keep both sides")
    segments = parse_conflicts(data)
    if segments is None:
        raise ConflictResolutionError("could not read the conflict markers")
    if not any(isinstance(item, ConflictBlock) for item in _walk_blocks(segments)):
        return data
    return b"".join(_resolve_segments(segments, keep=keep))


def apply_resolution(
    copies: list[ConflictedCopy], *, keep: str | None = None, keep_merge: bool = False
) -> list[ConflictedCopy]:
    """Write the chosen result into each copy and accept it.

    Every file is resolved in memory first, so a choice that does not fit one
    copy fails before any file changes. Each copy is copied into the trash
    before it is overwritten, so the conflicted version can be restored. Each
    copy is then accepted with `bless_marker`: doctor stops reporting it and
    the next sync carries it to the other harnesses.
    """
    planned: list[tuple[ConflictedCopy, dict[str, bytes]]] = []
    for copy in copies:
        files = tree_files(copy.skill_dir)
        if files is None:
            raise ConflictResolutionError(f"could not read {copy.skill_dir}")
        changes: dict[str, bytes] = {}
        for entry in copy.files:
            data = files.get(entry.name)
            if data is None:
                raise ConflictResolutionError(
                    f"{entry.name} disappeared from {copy.skill_dir}"
                )
            try:
                changes[entry.name] = resolve_text(
                    data, keep=keep, keep_merge=keep_merge
                )
            except ConflictResolutionError as exc:
                raise ConflictResolutionError(
                    f"{entry.name} in {copy.skill_dir}: {exc}"
                ) from exc
        planned.append((copy, changes))
    snapshots = []
    choice = "both sides" if keep_merge else keep
    try:
        with trash_batch():
            for copy, _ in planned:
                snapshots.append(
                    snapshot_copy(
                        copy.skill_dir,
                        target_format=copy.target_format,
                        reason=f"conflict resolution: kept {choice}",
                        action="conflict",
                        source_path=recorded_source(copy.skill_dir),
                    )
                )
    except (OSError, TrashError) as exc:
        for entry in snapshots:
            shutil.rmtree(entry.entry_dir, ignore_errors=True)
        raise ConflictResolutionError(
            f"could not save the conflicted copies to the trash: {exc}"
        ) from exc
    for copy, changes in planned:
        for name, data in changes.items():
            (copy.skill_dir / name).write_bytes(data)
        bless_marker(copy.skill_dir, source=recorded_source(copy.skill_dir))
    return [copy for copy, _ in planned]


def accept_pending(copies: list[PendingAccept]) -> list[PendingAccept]:
    """Bless each merge-written copy whose markers were removed by hand."""
    for item in copies:
        bless_marker(item.skill_dir, source=recorded_source(item.skill_dir))
    return copies
