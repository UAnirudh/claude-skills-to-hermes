"""Reverse conversion and profile-based sync."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from skill_bridge.agent_paths import detect_installed_agents, resolve_skill_path
from skill_bridge.config import BridgeConfig, SkillLocation, SyncProfile, load_config
from skill_bridge.converter import convert_skill, sweep_stale_holders
from skill_bridge.formats.base import load_exporters
from skill_bridge.locking import DEFAULT_LOCK_WAIT, exclusive_run, lock_path
from skill_bridge.models import AgentFormat, ConversionResult
from skill_bridge.parser import find_skills, load_skill
from skill_bridge.prune import (
    PruneOutcome,
    apply_removals,
    pending_fetch,
    plan_removals,
    source_disappeared,
)
from skill_bridge.provenance import (
    MARKER_FILENAME,
    marker_path,
    read_marker,
    tree_hash,
)
from skill_bridge.remote import checkout, checkout_dir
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
    profile: SyncProfile, *, project: Path | None = None, refresh: bool = False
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
    if profile.sources:
        return [_local(loc, refresh=refresh) for loc in profile.sources]
    return [_local(profile.source, refresh=refresh)] if profile.source else []


def _local(loc: SkillLocation, *, refresh: bool = False) -> SkillLocation:
    """``loc`` with a real directory, checking a git source out if needed."""
    if loc.git is None:
        return loc
    return replace(loc, path=checkout(loc.git, refresh=refresh))


def _git_origin(loc: SkillLocation, skill_dir: Path) -> dict[str, str] | None:
    """The repository record a copy converted from ``loc`` should carry.

    The checkout root is derived from the repository and ref alone, so the
    path inside it is what identifies the skill after a fetch recreates the
    tree at the same place.
    """
    if loc.git is None:
        return None
    try:
        inner = Path(os.path.relpath(skill_dir, checkout_dir(loc.git))).as_posix()
    except ValueError:  # different drives on Windows
        return None
    if inner.startswith(".."):
        return None  # not inside its own checkout: nothing to record
    origin = {"url": loc.git.url, "path": inner}
    if loc.git.ref:
        origin["ref"] = loc.git.ref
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
    slug: str,
    candidates: list[tuple[SkillLocation, Path]],
    chosen: tuple[SkillLocation, Path],
    pick: SourcePick | None,
) -> str | None:
    """Warn when the copy sync reads would discard an edit made elsewhere.

    Several harnesses holding one skill name is the normal state of an
    ``install --all`` profile, and copies nobody has touched are equal, so
    reporting the choice every run would be noise. The case worth a line is
    exactly the one where a copy somebody changed loses to one nobody did.

    A warning can afford to look only where something is newer than the marker
    (see `_maybe_edited_since_generated`), which is what keeps this check off
    the wide ``install --all`` path; `--newest` is the safe way out of it.
    """
    if _maybe_edited_since_generated(chosen[1]):
        return None
    edited = sorted(
        {
            loc.format.value
            for loc, skill_dir in candidates
            if skill_dir != chosen[1] and _maybe_edited_since_generated(skill_dir)
        }
    )
    if not edited:
        return None
    # A caller that already chose does not need to be told how to choose.
    hint = (
        ""
        if pick is not None
        else " (sync --newest keeps the edit; sync --prefer <harness> chooses)"
    )
    return (
        f"'{slug}' was edited in {', '.join(edited)} but synced from "
        f"{chosen[0].format.value}{hint}"
    )


def collect_source_skills(
    sources: list[SkillLocation],
    *,
    skill_name: str | None = None,
    pick: SourcePick | None = None,
    notes: dict[str, str] | None = None,
) -> list[tuple[SkillLocation, Path]]:
    """Discover skills across sources, de-duplicated by path and skill name.

    Two harnesses can hold a skill of the same name: the first source wins by
    default, and ``pick`` decides instead when there is more than one copy.
    ``notes`` receives, per chosen skill directory, a warning when that choice
    would discard an edit made in another harness.
    """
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

    entries: list[tuple[SkillLocation, Path]] = []
    for slug in order:
        candidates = by_slug[slug]
        chosen = _pick_copy(candidates, pick)
        if notes is not None and len(candidates) > 1:
            note = _duplicate_note(slug, candidates, chosen, pick)
            if note is not None:
                notes[os.path.realpath(chosen[1])] = note
        entries.append(chosen)
    return entries


def reverse_convert(
    source_format: AgentFormat,
    target_format: AgentFormat,
    *,
    source_path: Path | None = None,
    target_path: Path | None = None,
    scope: str = "global",
    project: Path | None = None,
    validate: bool = True,
) -> list[ConversionResult]:
    """
    Convert all skills from one agent's install directory to another.

    Example: Hermes ~/.hermes/skills -> Claude Code ~/.claude/skills
    """
    src_root = resolve_skill_path(source_format, scope=scope, project=project, override=source_path)
    dst_root = resolve_skill_path(target_format, scope=scope, project=project, override=target_path)

    if not src_root.is_dir():
        raise FileNotFoundError(f"Source skills directory not found: {src_root}")

    skills = find_skills(src_root)
    if not skills:
        raise FileNotFoundError(f"No skills found in {src_root}")

    same_root = os.path.realpath(src_root) == os.path.realpath(dst_root)

    results: list[ConversionResult] = []
    for skill_dir in skills:
        if same_root and source_format == target_format:
            continue
        results.append(convert_skill(skill_dir, target_format, dst_root, validate=validate))
    return results


def sync_skill_from(
    profile: SyncProfile,
    location: SkillLocation,
    skill_dir: Path,
) -> list[ConversionResult]:
    """Sync one skill from the harness where it lives to every other target."""
    if pending_fetch(skill_dir) is not None or source_disappeared(skill_dir):
        # The guards collect_source_skills applies also hold for the one skill
        # a watcher event pointed at.
        return []
    origin = _git_origin(location, skill_dir)
    results: list[ConversionResult] = []
    for target in profile.targets:
        if (
            target.format == location.format
            and os.path.realpath(target.path) == os.path.realpath(skill_dir.parent)
        ):
            continue
        results.append(
            convert_skill(
                skill_dir,
                target.format,
                target.path,
                validate=profile.validate,
                source_git=origin,
            )
        )
    return results


def sync_profile(
    profile: SyncProfile,
    *,
    skill_name: str | None = None,
    pick: SourcePick | None = None,
) -> list[ConversionResult]:
    """Convert source skills (one or many harnesses) to all targets in a profile."""
    # A run killed outright cannot clean up the directory it was staging in.
    for target in profile.targets:
        sweep_stale_holders(target.path)

    sources = profile_sources(profile, refresh=True)
    if not sources:
        raise FileNotFoundError(
            "No source harness found. Install or author skills somewhere first, "
            "or point 'sources' at a directory or a git repository in "
            "skill-bridge.yaml"
        )

    notes: dict[str, str] = {}
    entries = collect_source_skills(
        sources, skill_name=skill_name, pick=pick, notes=notes
    )
    if not entries:
        if skill_name:
            listed = ", ".join(s.describe() for s in sources)
            raise FileNotFoundError(f"Skill '{skill_name}' not found in: {listed}")
        listed = ", ".join(s.describe() for s in sources)
        raise FileNotFoundError(f"No skills under: {listed}")

    results: list[ConversionResult] = []
    for loc, skill_dir in entries:
        produced = sync_skill_from(profile, loc, skill_dir)
        note = notes.get(os.path.realpath(skill_dir))
        if note and produced:
            # Once per skill, not once per target: it describes the choice.
            produced[0].warnings.append(note)
        results.extend(produced)
    return results


def run_sync(
    profile_name: str | None = None,
    config_path: Path | None = None,
    *,
    skill_name: str | None = None,
    pick: SourcePick | None = None,
    lock_wait: float = DEFAULT_LOCK_WAIT,
) -> list[ConversionResult]:
    """Convert every source to every target, under the profile's run lock."""
    config: BridgeConfig = load_config(config_path)
    profile = config.get_profile(profile_name)
    with exclusive_run(lock_path(config.config_path), wait=lock_wait):
        return sync_profile(profile, skill_name=skill_name, pick=pick)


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
    with exclusive_run(lock_path(config.config_path), wait=lock_wait):
        plan = plan_removals(
            profile.targets, stale_only=stale_only, skill_name=skill_name
        )
        removed = [] if dry_run else apply_removals(plan.items)
    return PruneOutcome(plan=plan, removed=removed, dry_run=dry_run)
