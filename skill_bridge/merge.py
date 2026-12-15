"""Three-way merge of the files in a skill somebody edited in two harnesses.

`sync --newest` can only keep one copy: as soon as two harnesses hold edits of
their own, one of them has to lose. A merge instead combines them, using as the
common ancestor the copy's own source converted again — which is why only a copy
that records where it came from can be merged.

The merge is per file and, for text, per line: a change on one side becomes the
result where the other side left that line alone, and where both changed it
differently the file keeps both versions between ``<<<<<<<`` and ``>>>>>>>``
markers. Files that are not text cannot carry markers, so the accumulated side
wins and the file is reported as a conflict instead.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field


@dataclass
class MergeResult:
    """The merged files, and the ones that needed a decision."""

    files: dict[str, bytes] = field(default_factory=dict)
    #: Relative path -> why it could not be merged cleanly.
    conflicts: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Change:
    """Lines ``start:end`` of the base replaced by ``lines`` on one side."""

    start: int
    end: int
    lines: tuple[str, ...]


def merge_trees(
    base: dict[str, bytes],
    ours: dict[str, bytes],
    theirs: dict[str, bytes],
    *,
    ours_label: str = "ours",
    theirs_label: str = "theirs",
) -> MergeResult:
    """Merge two edited trees against the tree both of them came from."""
    result = MergeResult()
    for name in sorted(set(base) | set(ours) | set(theirs)):
        content, reason = merge_file(
            base.get(name),
            ours.get(name),
            theirs.get(name),
            ours_label=ours_label,
            theirs_label=theirs_label,
        )
        if content is not None:
            result.files[name] = content
        if reason is not None:
            result.conflicts[name] = reason
    return result


def merge_file(
    base: bytes | None,
    ours: bytes | None,
    theirs: bytes | None,
    *,
    ours_label: str = "ours",
    theirs_label: str = "theirs",
) -> tuple[bytes | None, str | None]:
    """Merge one file, returning its content (None deletes it) and a reason.

    ``None`` means the file is absent on that side. A side that left the file as
    the base had it is not a change, so the other side simply wins — including
    when it deleted the file.
    """
    if ours == theirs:
        return ours, None
    if ours == base:
        return theirs, None
    if theirs == base:
        return ours, None

    if ours is None or theirs is None:
        # One side deleted the file the other side edited: keep the edit rather
        # than drop somebody's work, and say that a person has to decide.
        kept = ours if ours is not None else theirs
        return kept, "deleted on one side and changed on the other"

    merged = _merge_text(base or b"", ours, theirs, ours_label, theirs_label)
    if merged is None:
        return ours, "both sides changed it differently and it is not text"
    lines, conflicted = merged
    return "".join(lines).encode("utf-8"), (
        "conflict markers written" if conflicted else None
    )


def _lines(data: bytes) -> list[str] | None:
    """A text file's lines, keeping their own line endings, or None."""
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


def _normalized_lines(data: bytes) -> list[str] | None:
    """A text file's lines with `\n` endings, or None when it is not text.

    Two harnesses on two platforms can hold the same copy with different line
    endings. Comparing raw lines would call every line a change and conflict
    the whole file, so endings are normalized before the merge and the chosen
    style is put back on the result.
    """
    lines = _lines(data)
    if lines is None:
        return None
    return [line.replace("\r\n", "\n") for line in lines]


def _merge_text(
    base: bytes, ours: bytes, theirs: bytes, ours_label: str, theirs_label: str
) -> tuple[list[str], bool] | None:
    """Line-merge two text files, or None when either is not text."""
    base_lines = _normalized_lines(base)
    ours_lines = _normalized_lines(ours)
    theirs_lines = _normalized_lines(theirs)
    if base_lines is None or ours_lines is None or theirs_lines is None:
        return None
    lines, conflicted = _merge_lines(
        base_lines, ours_lines, theirs_lines, ours_label, theirs_label
    )
    if b"\r\n" in base or b"\r\n" in ours or b"\r\n" in theirs:
        # The result keeps the Windows line endings, including the markers.
        lines = [line[:-1] + "\r\n" if line.endswith("\n") else line for line in lines]
    return lines, conflicted


def _changes(base: list[str], side: list[str]) -> list[_Change]:
    """Where ``side`` differs from ``base``, in base order."""
    matcher = difflib.SequenceMatcher(None, base, side, autojunk=False)
    return [
        _Change(first, last, tuple(side[new_first:new_last]))
        for tag, first, last, new_first, new_last in matcher.get_opcodes()
        if tag != "equal"
    ]


def _joins(change: _Change, start: int, end: int) -> bool:
    """Whether ``change`` belongs to the region ``start:end`` being merged.

    Strictly overlapping changes are one region. Two changes that merely touch
    (one ends where the other begins) are independent and merge cleanly; two
    that begin at the same point — an insertion beside an edit, say — do not.
    """
    if change.start < end:
        return True
    return start == end and change.start == end


def _apply(base: list[str], changes: list[_Change], start: int, end: int) -> list[str]:
    """``start:end`` of the base with one side's changes applied to it."""
    lines: list[str] = []
    position = start
    for change in changes:
        lines.extend(base[position : change.start])
        lines.extend(change.lines)
        position = change.end
    lines.extend(base[position:end])
    return lines


def _with_newline(lines: list[str]) -> list[str]:
    """``lines`` ending in a newline, so a following marker is on its own line."""
    if lines and not lines[-1].endswith("\n"):
        return [*lines[:-1], lines[-1] + "\n"]
    return lines


def _conflict(
    ours: list[str], theirs: list[str], ours_label: str, theirs_label: str
) -> list[str]:
    return [
        f"<<<<<<< {ours_label}\n",
        *_with_newline(ours),
        "=======\n",
        *_with_newline(theirs),
        f">>>>>>> {theirs_label}\n",
    ]


def _merge_lines(
    base: list[str],
    ours: list[str],
    theirs: list[str],
    ours_label: str,
    theirs_label: str,
) -> tuple[list[str], bool]:
    """Combine two sets of line changes, marking the regions that collide."""
    our_changes = _changes(base, ours)
    their_changes = _changes(base, theirs)
    merged: list[str] = []
    conflicted = False
    position = ours_at = theirs_at = 0

    while ours_at < len(our_changes) or theirs_at < len(their_changes):
        starts = []
        if ours_at < len(our_changes):
            starts.append(our_changes[ours_at].start)
        if theirs_at < len(their_changes):
            starts.append(their_changes[theirs_at].start)
        region_start = max(min(starts), position)
        region_end = region_start
        mine: list[_Change] = []
        other: list[_Change] = []

        grew = True
        while grew:
            grew = False
            while ours_at < len(our_changes) and _joins(
                our_changes[ours_at], region_start, region_end
            ):
                mine.append(our_changes[ours_at])
                region_end = max(region_end, our_changes[ours_at].end)
                ours_at += 1
                grew = True
            while theirs_at < len(their_changes) and _joins(
                their_changes[theirs_at], region_start, region_end
            ):
                other.append(their_changes[theirs_at])
                region_end = max(region_end, their_changes[theirs_at].end)
                theirs_at += 1
                grew = True
        if not region_end and not mine and not other:
            break  # nothing consumed: never loop on a region we cannot leave

        merged.extend(base[position:region_start])
        ours_region = _apply(base, mine, region_start, region_end) if mine else None
        theirs_region = _apply(base, other, region_start, region_end) if other else None
        if theirs_region is None:
            merged.extend(ours_region or [])
        elif ours_region is None:
            merged.extend(theirs_region)
        elif ours_region == theirs_region:
            merged.extend(ours_region)
        else:
            conflicted = True
            merged.extend(
                _conflict(ours_region, theirs_region, ours_label, theirs_label)
            )
        position = region_end

    merged.extend(base[position:])
    return merged, conflicted
