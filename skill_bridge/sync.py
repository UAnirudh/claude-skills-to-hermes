"""Reverse conversion and profile-based sync."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from skill_bridge.agent_paths import detect_installed_agents, resolve_skill_path
from skill_bridge.cache import expected_files
from skill_bridge.config import BridgeConfig, SkillLocation, SyncProfile, load_config
from skill_bridge.conflicts import conflict_files, describe_conflicts
from skill_bridge.converter import (
    ConversionPlan,
    DuplicateDestinationsError,
    ExistingCopiesError,
    convert_skill,
    duplicate_destinations,
    plan_skill,
    preflight_existing,
    sweep_stale_holders,
)
from skill_bridge.formats.base import load_exporters
from skill_bridge.locking import DEFAULT_LOCK_WAIT, exclusive_run, lock_path
from skill_bridge.merge import merge_trees
from skill_bridge.models import AgentFormat, ConversionResult
from skill_bridge.parser import find_skills, load_skill
from skill_bridge.provenance import (
    MARKER_FILENAME,
    marker_path,
    read_marker,
    resolve_source,
    tree_files,
    tree_hash,
)
from skill_bridge.prune import (
    PruneOutcome,
    apply_removals,
    pending_fetch,
    plan_removals,
    source_disappeared,
)
from skill_bridge.remote import (
    RefreshFailure,
    checkout,
    checkout_commit,
    checkout_dir,
    normalize_refresh_policy,
)
from skill_bridge.trash import trash_batch
from skill_bridge.utils import slugify_name

load_exporters()


def _detected_sources(
    scope: str, project: Path | None
) -> list[tuple[AgentFormat, Path, str]]:
    """Every harness directory in ``scope``; ``both`` keeps both copies.

    A harness can differ between scopes (a global Cursor install plus a
    project-only one), so both paths are kept instead of letting one shadow
    the other.
    """
    scopes = ["global", "project"] if scope == "both" else [scope]
    found: list[tuple[AgentFormat, Path, str]] = []
    seen: set[str] = set()
    for one_scope in scopes:
        detected = detect_installed_agents(scope=one_scope, project=project)
        for fmt, path in sorted(detected.items(), key=lambda kv: kv[0].value):
            key = os.path.realpath(path)
            if key in seen:
                continue
            seen.add(key)
            found.append((fmt, path, one_scope))
    return found


def sources_include_targets(profile: SyncProfile) -> bool:
    """True when ``sources: auto`` resolves to the targets themselves.

    A single-target profile imports from every *other* harness. A multi-target
    profile (``install --all``) has no other harnesses left, so each target is a
    source for the others instead; sync_profile still skips writing a skill
    into the directory it came from.
    """
    return profile.auto_sources and len(profile.targets) > 1


def profile_sources(
    profile: SyncProfile,
    *,
    project: Path | None = None,
    refresh: bool = False,
    on_refresh_failure: str | None = None,
    failures: list[RefreshFailure] | None = None,
    allow_fetch: bool = True,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> list[SkillLocation]:
    """Resolve a profile's source harnesses, expanding ``sources: auto``.

    A source that lives in git is checked out first and replaced by a location
    pointing at that checkout, so everything downstream reads a directory and
    never has to know where it came from. ``refresh`` asks each repository for
    its current commit; see `remote.checkout` for why that is not the default.
    """
    if profile.auto_sources:
        target_formats = {t.format for t in profile.targets}
        skip_targets = not sources_include_targets(profile)
        return [
            SkillLocation(format=fmt, path=path, scope=one_scope)
            for fmt, path, one_scope in _detected_sources(profile.source_scope, project)
            if not (skip_targets and fmt in target_formats)
        ]
    profile_policy = normalize_refresh_policy(profile.on_refresh_failure)
    if profile.sources:
        return [
            _local(
                loc,
                refresh=refresh,
                on_refresh_failure=_source_policy(
                    loc, profile_policy, on_refresh_failure
                ),
                failures=failures,
                allow_fetch=allow_fetch,
                lock_wait=lock_wait,
            )
            for loc in profile.sources
        ]
    if profile.source is None:
        return []
    return [
        _local(
            profile.source,
            refresh=refresh,
            on_refresh_failure=_source_policy(
                profile.source, profile_policy, on_refresh_failure
            ),
            failures=failures,
            allow_fetch=allow_fetch,
            lock_wait=lock_wait,
        )
    ]


def _source_policy(
    loc: SkillLocation, profile_policy: str, override: str | None
) -> str:
    """The refresh policy for one source: CLI flag, source setting, profile.

    An explicit `--refresh-failure` applies to every source of this run, so CI
    can be strict everywhere; otherwise a source's own setting beats the
    profile's, and a local source simply follows the profile.
    """
    if override:
        return normalize_refresh_policy(override)
    if loc.on_refresh_failure:
        return normalize_refresh_policy(loc.on_refresh_failure)
    return profile_policy


def _local(
    loc: SkillLocation,
    *,
    refresh: bool = False,
    on_refresh_failure: str = "warn",
    failures: list[RefreshFailure] | None = None,
    allow_fetch: bool = True,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> SkillLocation:
    """``loc`` with a real directory, checking a git source out if needed."""
    if loc.git is None:
        return loc
    return replace(
        loc,
        path=checkout(
            loc.git,
            refresh=refresh,
            on_failure=on_refresh_failure,
            failures=failures,
            allow_fetch=allow_fetch,
            lock_wait=lock_wait,
        ),
    )


def _git_origin(loc: SkillLocation, skill_dir: Path) -> dict[str, str] | None:
    """The repository record a copy converted from ``loc`` should carry.

    The checkout root is derived from the repository and ref alone, so the
    path inside it is what identifies the skill after a fetch recreates the
    tree at the same place.
    """
    if loc.git is None:
        return None
    try:
        # The skill folder comes from find_skills, which resolves the checkout,
        # while the cache path is used as written. A cache root reached through
        # a symbolic link (or a macOS /tmp alias) would otherwise make the
        # relative path start with '..', and the marker would lose its origin.
        inner = Path(
            os.path.relpath(Path(skill_dir).resolve(), checkout_dir(loc.git).resolve())
        ).as_posix()
    except ValueError:  # different drives on Windows
        return None
    if inner.startswith(".."):
        return None  # not inside its own checkout: nothing to record
    origin = {"url": loc.git.url, "path": inner}
    if loc.git.ref:
        origin["ref"] = loc.git.ref
    # The commit the checkout is at now, not the ref name: the ref moves, so
    # only the commit says what the copy was actually converted from.
    commit = checkout_commit(loc.git)
    if commit:
        origin["commit"] = commit
    return origin


def _skills_matching(root: Path, skill_name: str) -> list[Path]:
    """Skill directories ``root`` holds for a name or alias like ``My Skill``.

    A skill is named by its frontmatter ``name``, which need not match its
    folder: ``sync --skill my-fancy-skill`` must find ``My Fancy Skill/``.
    """
    wanted = slugify_name(skill_name)
    matched: list[Path] = []
    for skill_dir in find_skills(root):
        if slugify_name(skill_dir.name) == wanted:
            matched.append(skill_dir)
            continue
        try:
            if slugify_name(load_skill(skill_dir).name) == wanted:
                matched.append(skill_dir)
        except (OSError, ValueError):
            continue
    return matched


#: Chooses one of several harnesses' copies of the same skill.
SourcePick = Callable[[list[tuple[SkillLocation, Path]]], tuple[SkillLocation, Path]]


def prefer_harness(fmt: AgentFormat) -> SourcePick:
    """A chooser that takes the copy in ``fmt``, falling back to the first."""

    def pick(
        candidates: list[tuple[SkillLocation, Path]],
    ) -> tuple[SkillLocation, Path]:
        for loc, skill_dir in candidates:
            if loc.format == fmt:
                return loc, skill_dir
        return candidates[0]

    return pick


def _written_since_marker(skill_dir: Path) -> bool:
    """Whether anything in a copy may be newer than the marker beside it.

    The marker is written once the copy is complete, from the same clock as
    the files, so an untouched copy has nothing *strictly* newer than it and
    writing a copy never makes it look edited. Checking that reads directory
    entries instead of every file, which keeps a sync over a wide
    ``install --all`` profile from fingerprinting every copy the harnesses
    share. A deletion moves the directory's timestamp, so it shows up here too.
    """
    try:
        threshold = marker_path(skill_dir).stat().st_mtime_ns
        if os.stat(skill_dir).st_mtime_ns > threshold:
            return True
    except OSError:
        return True
    pending = [str(skill_dir)]
    try:
        while pending:
            # scandir hands back the stat it already read, so walking a copy
            # costs one directory read rather than a stat per file.
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.name == MARKER_FILENAME:
                        continue
                    if entry.stat(follow_symlinks=False).st_mtime_ns > threshold:
                        return True
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
    except OSError:
        return True
    return False


def _edited_since_generated(skill_dir: Path) -> bool:
    """True when a copy says something skill-bridge did not write into it.

    Compares content fingerprints, so an edit counts even when it kept the old
    file times. A generated copy that still matches the fingerprint in its
    marker is untouched output, so it cannot be the copy somebody edited. A
    copy with no marker, or one too old to carry a fingerprint, is authored by
    hand here.

    This reads every file, which is the right price where choosing wrong would
    discard an edit; `_maybe_edited_since_generated` is the cheap check for
    callers that only warn. Ordering the copies that pass is `newest_copy`'s
    job.
    """
    output_sha = read_marker(skill_dir).get("output-sha")
    if not output_sha:
        return True
    try:
        return tree_hash(skill_dir) != output_sha
    except OSError:
        return True


def _maybe_edited_since_generated(skill_dir: Path) -> bool:
    """`_edited_since_generated` for a copy something may have written to.

    Nothing is fingerprinted unless an entry is newer than the marker, so the
    copies nobody touched cost a directory read instead of every byte. An edit
    that put the old file time back is invisible to this check; `--newest`
    compares content and still sees it.
    """
    if not _written_since_marker(skill_dir):
        return False
    return _edited_since_generated(skill_dir)


def _newest_write_ns(skill_dir: Path) -> int:
    """The latest modification time of any file in a copy.

    ``SKILL.md`` alone cannot order two edited copies: a copy changed only in a
    reference file keeps its entry file's timestamp, so it would lose to one
    whose ``SKILL.md`` happens to be newer even though it is the copy somebody
    touched last. The marker is skipped for the same reason `tree_hash` skips
    it: it is written by sync itself and says nothing about the content.

    Directories are walked but not counted: a directory's timestamp moves
    whenever its entries do, so it would let the folder a sync just wrote
    outweigh a file somebody edited a moment earlier.
    """
    latest = -1
    pending = [str(skill_dir)]
    try:
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.name == MARKER_FILENAME:
                        continue
                    stat = entry.stat(follow_symlinks=False)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    else:
                        latest = max(latest, stat.st_mtime_ns)
    except OSError:
        return -1
    return latest


def newest_copy(
    candidates: list[tuple[SkillLocation, Path]],
) -> tuple[SkillLocation, Path]:
    """The copy edited last, judged by the newest write anywhere in it.

    Untouched copies skill-bridge generated are not candidates: their fresh
    timestamp is this sync's own output, not a change, and letting it win would
    overwrite the very edit this chooser exists to keep. Edited means the copy's
    content differs from the fingerprint in its marker, so an editor that puts
    the old file time back cannot make an edit look untouched, and the file that
    was edited need not be ``SKILL.md``. With nothing edited, the first copy
    wins, which is the plain behaviour.
    """
    edited = [c for c in candidates if _edited_since_generated(c[1])]
    return max(
        edited or candidates[:1], key=lambda candidate: _newest_write_ns(candidate[1])
    )


def _pick_copy(
    candidates: list[tuple[SkillLocation, Path]], pick: SourcePick | None
) -> tuple[SkillLocation, Path]:
    """The copy to sync when several harnesses hold the same skill name."""
    if pick is None or len(candidates) == 1:
        return candidates[0]
    return pick(candidates)


def _duplicate_note(
    candidates: list[tuple[SkillLocation, Path]],
    chosen: tuple[SkillLocation, Path],
    pick: SourcePick | None,
) -> str | None:
    """Warn when the copy sync reads would discard an edit made elsewhere.

    Several harnesses holding one skill name is the normal state of an
    ``install --all`` profile, and copies nobody has touched are equal, so
    reporting the choice every run would be noise. What is worth a line is an
    edit that loses: one copy somebody changed against one nobody did, or two
    edits where a plain sync can only keep one of them. A copy that was itself
    edited does not make the note optional — the other harness's copy was
    edited just as really, and naming both sides is the difference between a
    decision somebody made and a loss nobody sees.

    A warning can afford to look only where something is newer than the marker
    (see `_maybe_edited_since_generated`), which is what keeps this check off
    the wide ``install --all`` path; `--newest` is the safe way out of it.
    """
    # The name the run reports for the skill, so its note does not call it by
    # its folder instead — a folder can be renamed, the skill's name cannot.
    name = _folder_name(chosen[1])
    names = _copy_names([location for location, _ in candidates])
    index = candidates.index(chosen)
    edited = [
        name
        for position, name in enumerate(names)
        if position != index and _maybe_edited_since_generated(candidates[position][1])
    ]
    if not edited:
        return None
    if _maybe_edited_since_generated(chosen[1]):
        return (
            f"'{name}' was edited in {names[index]} and {', '.join(edited)}; "
            f"synced the {names[index]} copy, so the edits in "
            f"{', '.join(edited)} were not combined (sync --merge keeps them)"
        )
    # A caller that already chose does not need to be told how to choose.
    hint = (
        ""
        if pick is not None
        else " (sync --newest keeps the edit; sync --prefer <harness> chooses)"
    )
    return (
        f"'{name}' was edited in {', '.join(edited)} but synced from "
        f"{names[index]}{hint}"
    )


@dataclass
class _ChosenCopy:
    """The content one skill is synced from, and where it came from."""

    location: SkillLocation
    skill_dir: Path
    #: Set when the content is a merge staged for conversion: what to record as
    #: the copy's source, since the staged directory itself will be gone.
    provenance: Path | None = None
    merged_from: list[str] = field(default_factory=list)
    conflicts: dict[str, str] = field(default_factory=dict)
    #: Set when nobody asked for this merge: sync combined the copies on its
    #: own, so it has to say so rather than passing for a fan-out.
    implicit_merge: bool = False

    def describe(self) -> str:
        return " + ".join(dict.fromkeys(self.merged_from))


def _group_candidates(
    sources: list[SkillLocation], skill_name: str | None
) -> tuple[list[str], dict[str, list[tuple[SkillLocation, Path]]]]:
    """Every harness's copy of each skill name, in source order."""
    seen_paths: set[str] = set()
    by_slug: dict[str, list[tuple[SkillLocation, Path]]] = {}
    order: list[str] = []

    for loc in sources:
        root = loc.path
        if not root.is_dir():
            continue
        if skill_name:
            skill_dirs = _skills_matching(root, skill_name)
        else:
            skill_dirs = find_skills(root)

        for skill_dir in skill_dirs:
            real = os.path.realpath(skill_dir)
            if real in seen_paths:
                continue
            seen_paths.add(real)
            if pending_fetch(skill_dir) is not None:
                # Its repository is not checked out, so the copy is all there
                # is: converting it onward would keep stale content alive.
                continue
            if source_disappeared(skill_dir):
                # A copy whose source is gone must not feed the sync back into
                # another harness (which would resurrect a deleted skill).
                # `sync --prune` deletes it instead.
                continue
            slug = slugify_name(skill_dir.name)
            if slug not in by_slug:
                order.append(slug)
                by_slug[slug] = []
            by_slug[slug].append((loc, skill_dir))
    return order, by_slug


def _recorded_source(skill_dir: Path) -> Path | None:
    """Where a generated copy says it came from, if that is still readable."""
    marker = read_marker(skill_dir)
    if not marker.get("output-sha"):
        return None  # no fingerprint: no way to tell an edit from the source
    source = resolve_source(skill_dir, marker)
    return source if source is not None and source.is_dir() else None


def _regenerated_baseline(skill_dir: Path) -> tuple[dict[str, bytes], Path] | None:
    """The tree this copy was generated from, converted again.

    That conversion is the copy's common ancestor: what it says now minus this
    is what somebody changed in it. A copy whose source is gone, or whose shape
    predates the fingerprints, has none — so it cannot be merged.
    """
    source = _recorded_source(skill_dir)
    if source is None:
        return None
    marker = read_marker(skill_dir)
    try:
        target = AgentFormat(str(marker.get("target-format")))
        source_hash = tree_hash(source)
    except (OSError, ValueError):
        return None
    files, _problem = expected_files(source, target, source_hash)
    return None if files is None else (files, source)


def _write_tree(root: Path, files: dict[str, bytes]) -> None:
    """Write merged files under ``root``, creating their directories."""
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _read_comparable(
    skill_dir: Path, merge_format: AgentFormat, stage: Path, index: int
) -> dict[str, bytes] | None:
    """A copy's files, in the format the merge compares in.

    Two harnesses write the same skill differently — frontmatter, an injected
    section — so merging the raw trees would call every one of those differences
    an edit. A copy in another format is converted into the one being kept, the
    same conversion any target receives.
    """
    if _format_of(skill_dir) == merge_format:
        return tree_files(skill_dir)
    out = stage / "_incoming" / str(index)
    try:
        converted = convert_skill(skill_dir, merge_format, out, validate=False)
    except (OSError, ValueError):
        return None
    return tree_files(converted.output_dir)


def _format_of(skill_dir: Path) -> AgentFormat | None:
    """The harness format this copy was written for, per its marker."""
    try:
        return AgentFormat(str(read_marker(skill_dir).get("target-format")))
    except ValueError:
        return None


def _copy_names(locations: list[SkillLocation]) -> list[str]:
    """Name the copies a merge read, adding scope where the harness repeats.

    A project copy and a global copy of one format are two copies of the skill,
    but both are called "claude-code". A note built from the format names alone
    would collapse them into one and read as if the merge had combined a copy
    with itself.
    """
    formats = Counter(loc.format.value for loc in locations)
    return [
        f"{loc.format.value} ({loc.scope})"
        if formats[loc.format.value] > 1
        else loc.format.value
        for loc in locations
    ]


def _merge_candidates(
    slug: str, candidates: list[tuple[SkillLocation, Path]], stage: Path | None
) -> tuple[_ChosenCopy | None, str | None]:
    """Merge the copies somebody edited into one staged tree, and why not.

    A copy nobody touched is not part of a merge: it is what the merge would
    write anyway. Two edited copies are the minimum, and one that cannot say
    where it came from makes the whole skill fall back to choosing a copy, since
    merging it would drop edits nobody can compare; the second value gives sync
    the reason, so it can tell the user which edits it could not combine. None
    for the reason means there was nothing to merge in the first place. The
    copies themselves are only read; the result is written to a staging
    directory, which is what gets converted, so a merge never edits a source in
    place.
    """
    if stage is None:
        return None, None
    edited = [c for c in candidates if _edited_since_generated(c[1])]
    if len(edited) < 2:
        return None, None
    for loc, skill_dir in edited:
        if _recorded_source(skill_dir) is None:
            return (
                None,
                f"{loc.format.value} has no recorded source to merge against",
            )

    ordered = sorted(edited, key=lambda c: _newest_write_ns(c[1]), reverse=True)
    location, skill_dir = ordered[0]
    accumulator = tree_files(skill_dir)
    baseline = _regenerated_baseline(skill_dir)
    if accumulator is None or baseline is None:
        return None, f"no readable baseline for {location.format.value}"
    merged, provenance = accumulator, baseline[1]

    read_from = [location]
    conflicts: dict[str, str] = {}
    for index, (other_location, other_dir) in enumerate(ordered[1:]):
        other = _read_comparable(other_dir, location.format, stage, index)
        if other is None:
            return None, f"could not read the {other_location.format.value} copy"
        outcome = merge_trees(
            baseline[0],
            merged,
            other,
            ours_label=location.format.value,
            theirs_label=other_location.format.value,
        )
        merged = outcome.files
        conflicts.update(outcome.conflicts)
        read_from.append(other_location)

    staged = stage / slug
    _write_tree(staged, merged)
    try:
        load_skill(staged)
    except (OSError, ValueError):
        # Conflict markers ended up inside the frontmatter, which no format can
        # read. Fall back to a copy rather than fail the whole sync.
        return None, "the conflict markers landed in the frontmatter"
    return (
        _ChosenCopy(
            location=SkillLocation(format=location.format, path=stage, scope="custom"),
            skill_dir=staged,
            provenance=provenance,
            merged_from=_copy_names(read_from),
            conflicts=conflicts,
        ),
        None,
    )


def _merge_note(merged: _ChosenCopy) -> str | None:
    """What sync says about a merge: conflicts always, an unasked one too.

    A merge the user asked for that needed no resolution can stay quiet — they
    ran it, and nothing needs them. One sync runs on its own cannot: without a
    line the run reads as an ordinary fan-out, when what reached the targets is
    a combination of two harnesses' copies rather than one of them.
    """
    # Named as the merged copy reports itself, which is the folder the merge
    # is converted into — not the folder either source happened to live in.
    name = _folder_name(merged.skill_dir)
    if merged.conflicts:
        details = "; ".join(f"{file}: {why}" for file, why in merged.conflicts.items())
        return f"'{name}' merged from {merged.describe()} — {details}"
    if merged.implicit_merge:
        return (
            f"'{name}' combined {merged.describe()} without --merge: "
            "a copy a merge wrote is merged, not written over"
        )
    return None


def _merge_fallback_note(
    reason: str,
    chosen: tuple[SkillLocation, Path],
    candidates: list[tuple[SkillLocation, Path]],
) -> str:
    """Say a merge was wanted but impossible, and which copy was kept instead.

    Two edited copies and no merge is exactly the case a user cannot see for
    themselves: sync writes one harness's work and the other's is gone. Naming
    the reason and the copy that won is the difference between a silent loss and
    a decision somebody can act on.
    """
    dropped = sorted(
        {
            loc.format.value
            for loc, skill_dir in candidates
            if skill_dir != chosen[1] and _edited_since_generated(skill_dir)
        }
    )
    note = (
        f"'{_folder_name(chosen[1])}' could not be merged: {reason} — "
        f"kept the {chosen[0].format.value} copy"
    )
    if dropped:
        note += f"; edits in {', '.join(dropped)} were not combined"
    return note


def merge_written(skill_dir: Path) -> bool:
    """True when a merge — or an accept — wrote this copy.

    Those copies carry a decision rather than a hand edit: merged text, or a
    conflict somebody resolved. A plain sync must not write one over the other
    harnesses' copies, so `collect_source_entries` merges them instead.
    """
    return bool(read_marker(skill_dir).get("local-changes"))


def _unresolved_markers(skill_dir: Path) -> list[tuple[str, int]]:
    """Conflict markers in a copy a merge or an accept wrote, if any.

    Only a copy skill-bridge wrote with ``local-changes`` can hold markers it
    put there, and those are the copies a sync would otherwise fan out. Every
    other copy is not read at all: scanning all of them on every sync would put
    a tree read on the wide ``install --all`` path for a state only a merge
    creates. `doctor` reads every copy, so a marker somebody pasted into a
    hand-written skill is still reported there.
    """
    if not merge_written(skill_dir):
        return []
    return conflict_files(skill_dir)


def _conflict_note(slug: str, found: list[tuple[str, int]]) -> str:
    """What sync says about a copy it will not read because of its markers."""
    return (
        f"'{slug}' still has merge conflict markers in "
        f"{describe_conflicts(found)} and was not synced; resolve them first"
    )


def _folder_name(skill_dir: Path) -> str:
    """The folder a conversion of ``skill_dir`` lands in.

    Every exporter names its copy from the frontmatter ``name``, not from the
    source directory, so a folder somebody renamed (or a skill renamed inside
    its folder) can land somewhere else entirely. Only the rare skill without a
    readable name falls back to the directory's own name, as the exporter does.
    """
    try:
        return slugify_name(load_skill(skill_dir).name)
    except (OSError, ValueError):
        return slugify_name(skill_dir.name)


def _refused_copy(
    skill_dir: Path,
    found: list[tuple[str, int]],
    profile: SyncProfile,
) -> list[ConversionResult]:
    """Report a copy sync refuses to read, without writing anything anywhere.

    The result names the first target so the message reads like any other sync
    line; the directory it names is never created, and the warning says why.
    """
    if not profile.targets:
        return []
    slug = _folder_name(skill_dir)
    target = profile.targets[0]
    return [
        ConversionResult(
            source=skill_dir,
            target_format=target.format,
            output_dir=target.path / slug,
            skill_name=slug,
            warnings=[_conflict_note(slug, found)],
            skipped=True,
        )
    ]


def _unreadable_copy(
    skill_dir: Path, profile: SyncProfile, error: Exception
) -> list[ConversionResult]:
    """Report a copy that cannot be read, without writing anything anywhere.

    A malformed ``SKILL.md`` is one skill's problem, not the whole run's: the
    other skills still sync, and the result names the file to fix instead of
    ending in a traceback.
    """
    if not profile.targets:
        return []
    slug = slugify_name(skill_dir.name)
    target = profile.targets[0]
    return [
        ConversionResult(
            source=skill_dir,
            target_format=target.format,
            output_dir=target.path / slug,
            skill_name=slug,
            warnings=[f"'{slug}' could not be read ({error}) and was not synced"],
            skipped=True,
        )
    ]


def collect_source_entries(
    sources: list[SkillLocation],
    *,
    skill_name: str | None = None,
    pick: SourcePick | None = None,
    merge: bool = False,
    implicit_merge: bool = False,
    stage: Path | None = None,
    notes: dict[str, str] | None = None,
) -> list[_ChosenCopy]:
    """Discover skills across sources, de-duplicated by path and skill name.

    Two harnesses can hold a skill of the same name: the first source wins by
    default, and ``pick`` decides instead when there is more than one copy.
    ``merge`` combines the copies that were each edited against a regenerated
    baseline instead, falling back to the chosen copy when it cannot and noting
    why. A copy a merge wrote is combined with the other copies even without
    ``merge``: that is how a conflict somebody resolved by hand reaches the
    other harnesses without writing over their edits. ``implicit_merge`` says a
    caller forced ``merge`` on the user's behalf, so a combination it produces
    is still reported. ``notes`` receives, per chosen skill directory, what sync
    should say about it.
    """
    order, by_slug = _group_candidates(sources, skill_name)
    entries: list[_ChosenCopy] = []
    for slug in order:
        candidates = by_slug[slug]
        # A copy a merge left with unresolved markers is not a source: reading
        # it would copy those markers into every other harness. A clean copy of
        # the same skill is read instead; when there is none, `sync_skill_from`
        # reports the refusal rather than fanning the markers out.
        clean = [
            candidate
            for candidate in candidates
            if not _unresolved_markers(candidate[1])
        ]
        if clean:
            candidates = clean
        # A copy a merge wrote is a decision about this skill, and a plain sync
        # would write it over whatever the other harnesses hold. Combining the
        # two keeps their edits: the copy somebody just resolved a conflict in
        # is exactly the case that matters. Without a picker the copy read is the
        # first candidate, so nothing is picked here — the one choice below is
        # the only one, and only ``merge`` re-picks it.
        combining = merge or (
            pick is None and len(candidates) > 1 and merge_written(candidates[0][1])
        )
        why_not: str | None = None
        if combining and len(candidates) > 1:
            merged, why_not = _merge_candidates(slug, candidates, stage)
            if merged is not None:
                merged.implicit_merge = implicit_merge or not merge
                note = _merge_note(merged) if notes is not None else None
                if note is not None:
                    notes[os.path.realpath(merged.skill_dir)] = note
                entries.append(merged)
                continue
        # Without a merge, the copy edited last is the best of the copies that
        # cannot be combined: keeping an edit beats keeping the first in order.
        chosen = _pick_copy(candidates, pick or (newest_copy if merge else None))
        if notes is not None and len(candidates) > 1:
            note = (
                _merge_fallback_note(why_not, chosen, candidates)
                if why_not is not None
                else _duplicate_note(candidates, chosen, pick)
            )
            if note is not None:
                notes[os.path.realpath(chosen[1])] = note
        entries.append(_ChosenCopy(location=chosen[0], skill_dir=chosen[1]))
    return entries


def collect_source_skills(
    sources: list[SkillLocation],
    *,
    skill_name: str | None = None,
    pick: SourcePick | None = None,
    notes: dict[str, str] | None = None,
) -> list[tuple[SkillLocation, Path]]:
    """The copy each skill name syncs from; see `collect_source_entries`."""
    return [
        (entry.location, entry.skill_dir)
        for entry in collect_source_entries(
            sources, skill_name=skill_name, pick=pick, notes=notes
        )
    ]


def _reverse_destinations(
    source_format: AgentFormat,
    target_format: AgentFormat,
    *,
    source_path: Path | None,
    target_path: Path | None,
    scope: str,
    project: Path | None,
) -> tuple[Path, list[Path], bool]:
    """The target root, the skills to convert, and whether that converts nothing.

    One harness into itself writes every skill over the copy it was read from,
    so that pair is a no-op rather than a tree of replacements.
    """
    src_root = resolve_skill_path(
        source_format, scope=scope, project=project, override=source_path
    )
    dst_root = resolve_skill_path(
        target_format, scope=scope, project=project, override=target_path
    )
    if not src_root.is_dir():
        raise FileNotFoundError(f"Source skills directory not found: {src_root}")
    skills = find_skills(src_root)
    if not skills:
        raise FileNotFoundError(f"No skills found in {src_root}")
    same_root = os.path.realpath(src_root) == os.path.realpath(dst_root)
    return dst_root, skills, same_root and source_format == target_format


def plan_reverse(
    source_format: AgentFormat,
    target_format: AgentFormat,
    *,
    source_path: Path | None = None,
    target_path: Path | None = None,
    scope: str = "global",
    project: Path | None = None,
    validate: bool = True,
) -> list[ConversionPlan]:
    """List every copy ``reverse_convert`` would write, touching nothing.

    The destinations are the ones the run uses, so each plan carries the copy
    already in the way: a dry run names the copy a real run would refuse
    before anything is written, and the warnings are the ones it would print.
    A folder two skills would convert into is refused here too: listing both
    would tell a dry run the tree is fine when a real run writes neither.
    """
    dst_root, skills, noop = _reverse_destinations(
        source_format,
        target_format,
        source_path=source_path,
        target_path=target_path,
        scope=scope,
        project=project,
    )
    if noop:
        return []
    clashes = duplicate_destinations(skills, dst_root)
    if clashes:
        raise DuplicateDestinationsError(clashes)
    return [
        plan_skill(skill_dir, target_format, dst_root, validate=validate)
        for skill_dir in skills
    ]


def reverse_convert(
    source_format: AgentFormat,
    target_format: AgentFormat,
    *,
    source_path: Path | None = None,
    target_path: Path | None = None,
    scope: str = "global",
    project: Path | None = None,
    validate: bool = True,
    protect_existing: bool = False,
) -> list[ConversionResult]:
    """
    Convert all skills from one agent's install directory to another.

    Example: Hermes ~/.hermes/skills -> Claude Code ~/.claude/skills

    ``protect_existing`` refuses instead of replacing a destination copy
    skill-bridge did not write, or that somebody edited since
    (``ExistingCopiesError``), rather than silently overwriting it, and every
    destination is checked before any of them is written: a refusal leaves the
    target tree exactly as it was. `plan_reverse` lists the same destinations
    without writing to any of them.
    """
    dst_root, skills, noop = _reverse_destinations(
        source_format,
        target_format,
        source_path=source_path,
        target_path=target_path,
        scope=scope,
        project=project,
    )
    if noop:
        return []

    clashes = duplicate_destinations(skills, dst_root)
    if clashes:
        raise DuplicateDestinationsError(clashes)

    if protect_existing:
        # Every destination before any of them is written: converting until
        # the offending skill is reached would leave the ones before it done.
        refusals = preflight_existing(skills, dst_root)
        if refusals:
            raise ExistingCopiesError(refusals)

    with trash_batch():
        return [
            convert_skill(
                skill_dir,
                target_format,
                dst_root,
                validate=validate,
                protect_existing=protect_existing,
                trash_action="reverse",
            )
            for skill_dir in skills
        ]


def _write_targets(
    profile: SyncProfile,
    location: SkillLocation,
    skill_dir: Path,
    *,
    provenance: Path | None = None,
) -> list[SkillLocation]:
    """The targets `sync_skill_from` writes for a copy, in profile order.

    The copy's own harness is skipped — it already holds the content — unless
    the copy is a staged merge, which no harness holds.
    """
    return [
        target
        for target in profile.targets
        if provenance is not None
        or target.format != location.format
        or os.path.realpath(target.path) != os.path.realpath(skill_dir.parent)
    ]


def _planned_results(
    profile: SyncProfile, entry: _ChosenCopy
) -> list[ConversionResult]:
    """The writes `sync_skill_from` would make for one copy, without making them.

    Each target is converted into a directory that is thrown away, exactly as a
    real sync would convert it, so the warnings it reports — validation and the
    exporter's own — are the ones that run would print rather than a guess. The
    results name the paths a real run would write, so the report reads like it.
    """
    if pending_fetch(entry.skill_dir) is not None or source_disappeared(
        entry.skill_dir
    ):
        return []
    if entry.provenance is None:
        found = _unresolved_markers(entry.skill_dir)
        if found:
            return _refused_copy(entry.skill_dir, found, profile)
    origin = _git_origin(entry.location, entry.skill_dir)
    scratch = Path(tempfile.mkdtemp(prefix="skill-bridge-dry-run-"))
    try:
        results: list[ConversionResult] = []
        for target in _write_targets(
            profile, entry.location, entry.skill_dir, provenance=entry.provenance
        ):
            staged = scratch / target.format.value
            converted = convert_skill(
                entry.skill_dir,
                target.format,
                staged,
                validate=profile.validate,
                source_git=origin,
                provenance=entry.provenance,
                local_changes=entry.provenance is not None,
            )
            # The conversion has just landed the copy under its own name, which
            # a renamed source folder need not match; moving it onto the target
            # is the path a real run writes, not a guess at one.
            landed = converted.output_dir.relative_to(staged)
            results.append(
                ConversionResult(
                    source=entry.skill_dir,
                    target_format=target.format,
                    output_dir=target.path / landed,
                    skill_name=converted.skill_name,
                    warnings=converted.warnings,
                )
            )
        return results
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def sync_skill_from(
    profile: SyncProfile,
    location: SkillLocation,
    skill_dir: Path,
    *,
    provenance: Path | None = None,
) -> list[ConversionResult]:
    """Sync one skill from the harness where it lives to every other target.

    ``provenance`` marks ``skill_dir`` as a staged merge: it is written to every
    target (there is no harness copy to skip) and each copy records
    ``provenance`` as its source instead of the staging directory.
    """
    if pending_fetch(skill_dir) is not None or source_disappeared(skill_dir):
        # The guards collect_source_entries applies also hold for the one skill
        # a watcher event pointed at.
        return []
    if provenance is None:
        found = _unresolved_markers(skill_dir)
        if found:
            # A merged copy somebody has not finished. Converting it would copy
            # the markers into every target, so nothing is written until it is
            # resolved; the warning names the file to open. A staged merge is
            # exempt: markers are what it is meant to carry.
            return _refused_copy(skill_dir, found, profile)
    origin = _git_origin(location, skill_dir)
    results: list[ConversionResult] = []
    with trash_batch():
        for target in _write_targets(
            profile, location, skill_dir, provenance=provenance
        ):
            results.append(
                convert_skill(
                    skill_dir,
                    target.format,
                    target.path,
                    validate=profile.validate,
                    source_git=origin,
                    provenance=provenance,
                    local_changes=provenance is not None,
                    trash_action="sync",
                )
            )
    return results


def _edited_copies_note(profile: SyncProfile, skill_dir: Path) -> str | None:
    """What syncing one copy drops elsewhere, for a caller that has one copy.

    ``sync_profile`` sees every harness's copy of a name at once and can judge
    the choice it made. A watch event points at the one copy that changed, so
    it asks here rather than syncing the whole profile and reading a different
    copy back. One source holds one copy of a name, so there is nothing to
    check there — and no directory scan on the common single-harness watch.
    """
    sources = profile_sources(profile)
    if len(sources) < 2:
        return None
    slug = slugify_name(skill_dir.name)
    _, by_slug = _group_candidates(sources, skill_dir.name)
    candidates = by_slug.get(slug, [])
    if len(candidates) < 2:
        return None
    real = os.path.realpath(skill_dir)
    chosen = next((c for c in candidates if os.path.realpath(c[1]) == real), None)
    if chosen is None:
        return None
    return _duplicate_note(candidates, chosen, None)


def sync_changed_skill(
    profile: SyncProfile, location: SkillLocation, skill_dir: Path
) -> list[ConversionResult]:
    """Sync one changed copy, saying what choosing it leaves behind.

    A watcher reacts to one file instead of running the whole profile, so it
    never reaches the choice `collect_source_entries` reports. The note is
    worked out before the sync writes: afterwards the copy it overwrote is
    exactly what sync wrote, and the edit it dropped would look untouched.
    """
    note = _edited_copies_note(profile, skill_dir)
    try:
        results = sync_skill_from(profile, location, skill_dir)
    except (OSError, ValueError) as exc:
        return _unreadable_copy(skill_dir, profile, exc)
    if note and results and not results[0].skipped:
        results[0].warnings.append(note)
    return results


def sync_profile(
    profile: SyncProfile,
    *,
    skill_name: str | None = None,
    on_refresh_failure: str | None = None,
    failures: list[RefreshFailure] | None = None,
    pick: SourcePick | None = None,
    merge: bool = False,
    implicit_merge: bool = False,
    dry_run: bool = False,
    allow_fetch: bool = True,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> list[ConversionResult]:
    """Convert source skills (one or many harnesses) to all targets in a profile.

    ``merge`` combines copies edited in more than one harness instead of picking
    one; see `collect_source_entries`. ``implicit_merge`` marks a ``merge`` the
    caller decided on rather than the user, so its result is reported.
    ``dry_run`` plans the same writes and reports them without writing to any
    target. The merges it would combine are still worked out, in the temporary
    directory a merge uses, so its notes read the same and the copies are only
    read; each write is converted into a directory thrown away afterwards, so
    its warnings read the same too.

    ``on_refresh_failure`` overrides the profile's setting, so a CI job can ask
    for the strict behaviour without editing the config it shares. ``failures``
    collects each repository that could not be refreshed, for the caller to
    report: the default policy keeps the last checkout and only says so.
    ``allow_fetch=False`` is `--offline`: the checkouts in the cache are used
    as they are, and one that is missing is an error rather than a clone.
    """
    if merge and pick is not None:
        raise ValueError("Use pick or merge, not both")
    # A run killed outright cannot clean up the directory it was staging in.
    for target in profile.targets:
        sweep_stale_holders(target.path)

    sources = profile_sources(
        profile,
        # Offline means the cache is the source of truth for this run, so there
        # is nothing to refresh: fetching is what `--offline` turns off, and a
        # refresh without it would only be a network call by another name.
        refresh=allow_fetch,
        on_refresh_failure=on_refresh_failure,
        failures=failures,
        allow_fetch=allow_fetch,
        lock_wait=lock_wait,
    )
    if not sources:
        raise FileNotFoundError(
            "No source harness found. Install or author skills somewhere first, "
            "or point 'sources' at a directory or a git repository in "
            "skill-bridge.yaml"
        )

    # A copy a merge wrote is combined even on a plain sync, so the staging
    # directory is needed whenever two harnesses could hold one skill.
    stage = (
        Path(tempfile.mkdtemp(prefix="skill-bridge-merge-"))
        if merge or len(sources) > 1
        else None
    )
    try:
        notes: dict[str, str] = {}
        entries = collect_source_entries(
            sources,
            skill_name=skill_name,
            pick=pick,
            merge=merge,
            implicit_merge=implicit_merge,
            stage=stage,
            notes=notes,
        )
        if not entries:
            listed = ", ".join(s.describe() for s in sources)
            if skill_name:
                raise FileNotFoundError(f"Skill '{skill_name}' not found in: {listed}")
            raise FileNotFoundError(f"No skills under: {listed}")

        # A copy is picked per directory name, and two directories can still
        # name the same skill: both would land in one target folder, where the
        # second replaces the first. Refuse before any target is written, in a
        # dry run too, which would otherwise report both as a planned write.
        clashes = [
            clash
            for target in profile.targets
            for clash in duplicate_destinations(
                [entry.skill_dir for entry in entries], target.path
            )
        ]
        if clashes:
            raise DuplicateDestinationsError(clashes)

        results: list[ConversionResult] = []
        with trash_batch():
            for entry in entries:
                try:
                    if dry_run:
                        produced = _planned_results(profile, entry)
                    else:
                        produced = sync_skill_from(
                            profile,
                            entry.location,
                            entry.skill_dir,
                            provenance=entry.provenance,
                        )
                except (OSError, ValueError) as exc:
                    # One unreadable skill must not stop the rest of the profile.
                    produced = _unreadable_copy(entry.skill_dir, profile, exc)
                note = notes.get(os.path.realpath(entry.skill_dir))
                if note and produced:
                    # Once per skill, not once per target: it describes the choice.
                    produced[0].warnings.append(note)
                results.extend(produced)
        return results
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


def run_sync(
    profile_name: str | None = None,
    config_path: Path | None = None,
    *,
    skill_name: str | None = None,
    on_refresh_failure: str | None = None,
    failures: list[RefreshFailure] | None = None,
    pick: SourcePick | None = None,
    merge: bool = False,
    dry_run: bool = False,
    allow_fetch: bool = True,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> list[ConversionResult]:
    """Convert every source to every target, under the profile's run lock."""
    config: BridgeConfig = load_config(config_path)
    profile = config.get_profile(profile_name)
    run_lock = lock_path(config.config_path)
    with exclusive_run(run_lock, wait=lock_wait), trash_batch(lock_paths=[run_lock]):
        return sync_profile(
            profile,
            skill_name=skill_name,
            on_refresh_failure=on_refresh_failure,
            failures=failures,
            pick=pick,
            merge=merge,
            dry_run=dry_run,
            allow_fetch=allow_fetch,
            lock_wait=lock_wait,
        )


def run_prune(
    profile_name: str | None = None,
    config_path: Path | None = None,
    *,
    skill_name: str | None = None,
    stale_only: bool = True,
    dry_run: bool = False,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> PruneOutcome:
    """Delete generated copies whose recorded source disappeared.

    ``dry_run`` plans the same removals and reports them without writing. Runs
    under the profile's lock: what it deletes depends on what a concurrent sync
    may be writing.
    """
    config: BridgeConfig = load_config(config_path)
    profile = config.get_profile(profile_name)
    run_lock = lock_path(config.config_path)
    with exclusive_run(run_lock, wait=lock_wait), trash_batch(lock_paths=[run_lock]):
        plan = plan_removals(
            profile.targets, stale_only=stale_only, skill_name=skill_name
        )
        removed = [] if dry_run else apply_removals(plan.items)
    return PruneOutcome(plan=plan, removed=removed, dry_run=dry_run)
