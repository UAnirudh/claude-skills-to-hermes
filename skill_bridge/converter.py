"""Orchestrate skill conversion across formats."""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from skill_bridge.formats.base import get_exporter, load_exporters
from skill_bridge.models import AgentFormat, ConversionResult, SkillBundle
from skill_bridge.parser import find_skills, load_skill
from skill_bridge.provenance import (
    is_bridge_generated,
    read_marker,
    tree_hash,
    write_marker,
)
from skill_bridge.trash import TrashError, snapshot_copy, trash_batch
from skill_bridge.utils import STAGING_PREFIX, slugify_name
from skill_bridge.validator import validate_skill


def default_output_root(fmt: AgentFormat, base: Path | None = None) -> Path:
    load_exporters()
    exporter = get_exporter(fmt)
    root = base or Path.cwd()
    return root / exporter.default_output_subdir


#: How long a staging holder may linger before it is surely a crashed run's.
STAGING_MAX_AGE = 24 * 60 * 60


def sweep_stale_holders(
    skills_root: Path,
    *,
    max_age: float = STAGING_MAX_AGE,
    now: float | None = None,
) -> list[Path]:
    """Delete staging holders a killed run left beside ``skills_root``.

    A conversion stages in a sibling of the skills directory and renames the
    result into place, so a process killed outright never gets to clean up.
    Only directories carrying the staging prefix are considered, never
    symlinks, and only once they are older than ``max_age``: a fresh holder may
    belong to a sync still running.
    """
    parent = Path(skills_root).expanduser().parent
    if not parent.is_dir():
        return []
    cutoff = (time.time() if now is None else now) - max_age
    removed: list[Path] = []
    for entry in sorted(parent.glob(f"{STAGING_PREFIX}*")):
        if entry.is_symlink() or not entry.is_dir():
            continue
        try:
            if entry.stat().st_mtime > cutoff:
                continue
            shutil.rmtree(entry)
        except OSError:
            continue  # in use, or not ours to remove
        removed.append(entry)
    return removed


def _swap_into_place(staged: Path, dest: Path, *, holder: Path) -> None:
    """Move ``staged`` onto ``dest`` without ever exposing a partial copy.

    ``os.replace`` cannot put a directory on top of a non-empty one, so an
    existing copy is renamed into ``holder`` first — outside the skills root,
    so nothing scanning for skills can see it. The destination is then absent
    for an instant, which a concurrent sync reads as "not there yet", never as
    a half-written skill. If the second rename fails, the old copy goes back.
    """
    previous: Path | None = None
    if dest.exists() or dest.is_symlink():
        previous = holder / "previous"
        os.replace(dest, previous)
    try:
        os.replace(staged, dest)
    except OSError:
        if previous is not None and not dest.exists():
            os.replace(previous, dest)
        raise


def _validation_warnings(bundle: SkillBundle, validate: bool) -> list[str]:
    """The warnings a run says before exporting, shared by a plan and a run."""
    if not validate:
        return []
    report = validate_skill(bundle, strict_dir_name=False)
    return [
        f"[{issue.level}] {issue.field}: {issue.message}" for issue in report.issues
    ]


def convert_skill(
    source: Path,
    target_format: AgentFormat,
    output_root: Path | None = None,
    *,
    validate: bool = True,
    source_git: dict[str, str] | None = None,
    provenance: Path | None = None,
    local_changes: bool = False,
    protect_existing: bool = False,
    trash_action: str = "convert",
) -> ConversionResult:
    """Convert one skill directory into ``target_format``.

    ``provenance`` names the directory the copy should record as its source when
    that is not the tree being converted: a merge stages its result in a
    temporary directory, which must never be recorded because it will be gone by
    the next run. ``local_changes`` marks a copy whose content the source cannot
    reproduce, so a later source change is a decision rather than a refresh.
    ``protect_existing`` refuses instead of replacing a copy already at the
    destination that skill-bridge did not write, or that somebody edited since
    (``ExistingCopyError``); a caller that planned every copy it touches —
    `sync`, `adopt` — leaves it off and replaces the copy it chose.
    """
    load_exporters()
    bundle = load_skill(source)
    warnings = _validation_warnings(bundle, validate)

    # Fingerprint the source before exporting, so `doctor` can tell a copy is
    # behind without converting anything again.
    recorded = Path(provenance) if provenance is not None else bundle.root
    source_hash = (
        tree_hash(bundle.root) if recorded == bundle.root else tree_hash(recorded)
    )
    exporter = get_exporter(target_format)
    out = Path(output_root or default_output_root(target_format))
    out.mkdir(parents=True, exist_ok=True)
    # Stage beside the skills root: same filesystem, so the final rename is
    # atomic, but outside the directories sync and doctor scan, so an
    # interrupted run cannot leave a half-written skill looking like a real
    # one. The marker is written while staged, so it arrives with the copy.
    holder = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=out.parent))
    try:
        result = exporter.export(bundle, holder)
        write_marker(
            result.output_dir,
            source_format=bundle.source_format,
            target_format=target_format,
            source_path=recorded,
            source_hash=source_hash,
            output_hash=tree_hash(result.output_dir),
            source_git=source_git,
            local_changes=local_changes,
        )
        final_dir = out / Path(result.output_dir).relative_to(holder)
        replaced = None
        existing = _existing_copy(final_dir)
        if existing is not None and (not existing.generated or existing.edited):
            if protect_existing:
                raise ExistingCopyError(existing)
            # A run that was allowed to replace it says so afterwards: the
            # copy is somebody's work, not one this run could refresh.
            replaced = (
                "a hand-written skill"
                if not existing.generated
                else "a copy edited by hand"
            )
        trash_entry = None
        if existing is not None:
            reason = (
                f"replaced {replaced}"
                if replaced is not None
                else "refreshed from its source"
            )
            with trash_batch():
                try:
                    trash_entry = snapshot_copy(
                        final_dir,
                        target_format=target_format,
                        reason=reason,
                        action=trash_action,
                        source_path=recorded,
                    )
                except (OSError, TrashError) as exc:
                    raise OSError(
                        f"could not save {final_dir} to the trash before replacing it: {exc}"
                    ) from exc
        _swap_into_place(Path(result.output_dir), final_dir, holder=holder)
        result.replaced = replaced
        result.trash_id = trash_entry.id if trash_entry is not None else None
    finally:
        shutil.rmtree(holder, ignore_errors=True)

    result.output_dir = final_dir
    result.warnings = warnings + result.warnings
    return result


@dataclass(frozen=True)
class ExistingCopy:
    """A copy already where a conversion would land.

    ``generated`` says skill-bridge wrote it, which is the only kind a run
    may replace freely; ``edited`` says its contents are no longer what its
    own marker recorded, so a run would throw away somebody's work.
    """

    path: Path
    generated: bool
    edited: bool


def _existing_copy(path: Path) -> ExistingCopy | None:
    """The copy already at ``path``, if there is one, and what a run risks."""
    if not (path.exists() or path.is_symlink()):
        return None
    generated = is_bridge_generated(path)
    recorded = read_marker(path).get("output-sha")
    edited = False
    if generated and recorded:
        try:
            edited = tree_hash(path) != recorded
        except OSError:
            edited = True  # unreadable: not ours to overwrite blind
    return ExistingCopy(path=path, generated=generated, edited=edited)


class ExistingCopyError(RuntimeError):
    """A conversion would replace a copy it may not overwrite without --force.

    Raised only for a caller that asked for the guard (``protect_existing``):
    the copy is either not ours to replace at all, or its edits are somebody's
    work, and either way the run is refused rather than silently made.
    """

    def __init__(self, existing: ExistingCopy) -> None:
        self.existing = existing
        what = (
            "a hand-written skill"
            if not existing.generated
            else "a copy edited by hand"
        )
        super().__init__(
            f"{what} is already at {existing.path}; pass --force to replace it"
        )


class ExistingCopiesError(RuntimeError):
    """A run over a tree would replace copies it may not overwrite.

    Every destination is checked before any of them is written, so the copies
    that would stop a one-at-a-time run are listed together and none of them
    has been replaced. Each line is the message an ``ExistingCopyError``
    carries for one copy.
    """

    def __init__(self, refusals: list[ExistingCopy]) -> None:
        self.refusals = list(refusals)
        super().__init__("\n".join(str(ExistingCopyError(r)) for r in self.refusals))


@dataclass(frozen=True)
class ConversionPlan:
    """What ``convert_skill`` would write, listed without writing any of it."""

    skill_name: str
    target_format: AgentFormat
    #: Where the copy would land, which a plan never creates.
    output_dir: Path
    #: Files the exporter would write, relative to ``output_dir``, in order.
    files: list[Path]
    warnings: list[str] = field(default_factory=list)
    #: The copy already there, which a run would replace, if any.
    existing: ExistingCopy | None = None


def plan_skill(
    source: Path,
    target_format: AgentFormat,
    output_root: Path | None = None,
    *,
    validate: bool = True,
) -> ConversionPlan:
    """List the copy ``convert_skill`` would write, touching nothing.

    The export still runs, in a temporary directory — which is where a real
    run stages its copy too — so the files and the warnings are the ones a run
    would produce. The output folder is never created, no staging holder is
    left anywhere, and nothing is renamed into place. The provenance marker
    is not listed: it is written by the conversion, not by the exporter.
    """
    load_exporters()
    bundle = load_skill(source)
    warnings = _validation_warnings(bundle, validate)
    exporter = get_exporter(target_format)
    out = Path(output_root or default_output_root(target_format))
    # In the system temp directory, never beside the output root: that folder
    # must not be created, not even for the length of a run.
    holder = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX))
    try:
        result = exporter.export(bundle, holder)
        copy = Path(result.output_dir)
        files = sorted(
            path.relative_to(copy) for path in copy.rglob("*") if path.is_file()
        )
        output_dir = out / copy.relative_to(holder)
    finally:
        shutil.rmtree(holder, ignore_errors=True)
    return ConversionPlan(
        skill_name=bundle.name,
        target_format=target_format,
        output_dir=output_dir,
        files=files,
        warnings=warnings + result.warnings,
        existing=_existing_copy(output_dir),
    )


def preflight_existing(
    skill_dirs: list[Path],
    output_root: Path,
) -> list[ExistingCopy]:
    """Every copy a run over ``skill_dirs`` would refuse to replace.

    A run over a tree asks this before converting any skill, so a copy it may
    not replace is found before an earlier skill has been written and the rest
    are left unconverted. The destination is the one ``convert_skill`` renames
    into place — ``output_root`` plus the exporter's name for the skill — so
    checking a tree parses each SKILL.md instead of exporting every skill a
    second time only to learn where it would land.
    """
    found: list[ExistingCopy] = []
    for skill_dir in skill_dirs:
        name = slugify_name(load_skill(skill_dir).name)
        existing = _existing_copy(output_root / name)
        if existing is not None and (not existing.generated or existing.edited):
            found.append(existing)
    return found


@dataclass(frozen=True)
class DestinationClash:
    """Source skills whose copies would land in the same target folder.

    A conversion names its copy after the skill, so two skills that share a
    name — one per subdirectory of a tree — plan the same folder, where the
    second conversion replaces the one before it without a word.
    """

    path: Path
    skills: list[Path]


class DuplicateDestinationError(RuntimeError):
    """Two source skills convert to one folder, so one would replace the other.

    ``--force`` does not help here: the copy being replaced is one the same
    run wrote a moment earlier, not somebody's work, so nothing deliberate
    could mean it.
    """

    def __init__(self, clash: DestinationClash) -> None:
        self.clash = clash
        names = [str(path) for path in clash.skills]
        joined = ", ".join(names[:-1]) + f" and {names[-1]}"
        what = "both convert" if len(names) == 2 else "all convert"
        super().__init__(f"{joined} {what} to the same folder ({clash.path})")


class DuplicateDestinationsError(RuntimeError):
    """A run over a tree would overwrite a conversion it wrote itself.

    Every folder more than one skill lands in is checked before any of them is
    written, so the tree is left as it was rather than converted up to the
    second skill with that name. Each line is the message a
    ``DuplicateDestinationError`` carries for one folder.
    """

    def __init__(self, clashes: list[DestinationClash]) -> None:
        self.clashes = list(clashes)
        super().__init__(
            "\n".join(str(DuplicateDestinationError(c)) for c in self.clashes)
        )


def duplicate_destinations(
    skill_dirs: list[Path],
    output_root: Path,
) -> list[DestinationClash]:
    """Every folder more than one of ``skill_dirs`` would be written to.

    The destination is the one ``convert_skill`` renames into place —
    ``output_root`` plus the exporter's name for the skill — so a run over a
    tree refuses before it writes, instead of converting the first skill and
    then quietly replacing it with the next one that shares its name.
    """
    if len(skill_dirs) < 2:
        return []
    found: dict[Path, list[Path]] = {}
    for skill_dir in skill_dirs:
        name = slugify_name(load_skill(skill_dir).name)
        found.setdefault(output_root / name, []).append(skill_dir)
    return [
        DestinationClash(path=path, skills=dirs)
        for path, dirs in found.items()
        if len(dirs) > 1
    ]


def _batch_destinations(
    source_root: Path,
    target_formats: list[AgentFormat],
    output_base: Path | None,
) -> tuple[list[Path], list[tuple[AgentFormat, Path]]]:
    """The tree's skills, and where each target format would write them."""
    load_exporters()
    skills = find_skills(source_root)
    if not skills:
        raise FileNotFoundError(f"No skills found under {source_root}")
    base = output_base or Path.cwd() / "converted-skills"
    placements = [
        (fmt, base / fmt.value / get_exporter(fmt).default_output_subdir)
        for fmt in target_formats
    ]
    return skills, placements


def plan_batch(
    source_root: Path,
    target_formats: list[AgentFormat],
    output_base: Path | None = None,
    *,
    validate: bool = True,
) -> list[ConversionPlan]:
    """List every copy ``convert_batch`` would write, touching nothing.

    The destinations are the ones the run uses, so each plan carries the copy
    already in the way: a dry run names the copy a real run would refuse
    instead of converting the tree only to say so. A folder two skills would
    convert into is refused here too: listing both would tell a dry run the
    tree is fine when a real run writes neither copy.
    """
    skills, placements = _batch_destinations(source_root, target_formats, output_base)
    clashes = [
        clash
        for _fmt, out in placements
        for clash in duplicate_destinations(skills, out)
    ]
    if clashes:
        raise DuplicateDestinationsError(clashes)
    return [
        plan_skill(skill_dir, fmt, out, validate=validate)
        for fmt, out in placements
        for skill_dir in skills
    ]


def convert_batch(
    source_root: Path,
    target_formats: list[AgentFormat],
    output_base: Path | None = None,
    *,
    validate: bool = True,
    protect_existing: bool = False,
) -> list[ConversionResult]:
    """Convert a whole tree; ``protect_existing`` refuses rather than replaces."""
    skills, placements = _batch_destinations(source_root, target_formats, output_base)
    clashes = [
        clash
        for _fmt, out in placements
        for clash in duplicate_destinations(skills, out)
    ]
    if clashes:
        raise DuplicateDestinationsError(clashes)
    if protect_existing:
        # Every destination of every format before any of them is written, so
        # a refusal leaves the whole tree as it was rather than half done.
        refusals = [
            existing
            for _fmt, out in placements
            for existing in preflight_existing(skills, out)
        ]
        if refusals:
            raise ExistingCopiesError(refusals)

    results: list[ConversionResult] = []
    with trash_batch():
        for fmt, out in placements:
            for skill_dir in skills:
                results.append(
                    convert_skill(
                        skill_dir,
                        fmt,
                        out,
                        validate=validate,
                        protect_existing=protect_existing,
                        trash_action="batch",
                    )
                )
    return results
