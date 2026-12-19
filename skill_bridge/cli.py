"""Skill Bridge CLI."""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click
import yaml
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from skill_bridge import checks
from skill_bridge.add import (
    AddError,
    add_profile,
    discover_repository,
    profile_for_repository,
    source_with_subdir,
    target_locations,
)
from skill_bridge.adopt import ACTION_ERROR, AdoptReport, run_adopt
from skill_bridge.agent_paths import (
    detect_installed_agents,
    global_skill_root,
    resolve_skill_path,
)
from skill_bridge.annotations import annotations as annotation_lines
from skill_bridge.annotations import sarif as sarif_log
from skill_bridge.cache import cache_root
from skill_bridge.cache import checkouts as cached_checkouts
from skill_bridge.cache import conversions as cached_conversions
from skill_bridge.cache import prune as prune_cache
from skill_bridge.compat import lossy_fields
from skill_bridge.config import (
    DEFAULT_CONFIG_NAME,
    BridgeConfig,
    SkillLocation,
    SyncProfile,
    auto_import_config,
    config_files_for_targets,
    config_snapshots_for,
    forget_targets,
    init_config_interactive,
    load_config,
    save_config,
    update_auto_import_config,
)
from skill_bridge.conflicts import (
    ConflictedCopy,
    ConflictResolutionError,
    accept_pending,
    apply_resolution,
    find_conflicts,
    find_pending_accepts,
)
from skill_bridge.converter import (
    ConversionPlan,
    DuplicateDestinationsError,
    ExistingCopiesError,
    ExistingCopyError,
    convert_batch,
    convert_skill,
    duplicate_destinations,
    plan_batch,
    plan_skill,
    preflight_existing,
)
from skill_bridge.diff import diff_profile
from skill_bridge.diff import render as render_diff
from skill_bridge.doctor import (
    CONFLICTED,
    EDITED,
    LOSSY,
    OUT_OF_SYNC,
    OUTDATED,
    STALE,
    UNFETCHED,
    UNREADABLE,
    DoctorReport,
    RepairResult,
    accept_edits,
    diagnose,
    diagnose_profiles,
    profiles_to_dict,
    repair,
    report_schema,
    report_to_dict,
)
from skill_bridge.formats.base import all_exporters, get_exporter, load_exporters
from skill_bridge.lint import lint_matrix, lint_skill
from skill_bridge.locking import (
    DEFAULT_LOCK_WAIT,
    LockTimeout,
    exclusive_locks,
    exclusive_run,
    lock_path,
)
from skill_bridge.models import AgentFormat
from skill_bridge.parser import find_skills, load_skill
from skill_bridge.provenance import is_bridge_generated, read_marker
from skill_bridge.prune import RemovalItem, RemovalPlan, apply_removals, plan_removals
from skill_bridge.remote import (
    GitSource,
    RefreshFailure,
    RemoteError,
    checkout,
    checkout_dir,
    repo_slug,
)
from skill_bridge.sync import (
    newest_copy,
    plan_reverse,
    prefer_harness,
    reverse_convert,
    run_prune,
    run_sync,
    sync_profile,
)
from skill_bridge.trash import (
    DamagedEntry,
    RestoreOutcome,
    RestorePreview,
    TrashEntry,
    TrashError,
    damaged_entry_size,
    empty_trash,
    find_entry,
    is_protected_entry,
    list_damaged_trash,
    list_trash,
    parse_age,
    parse_size,
    preview_restore_entries,
    preview_undo_last,
    prune_trash,
    remove_damaged_trash,
    remove_entry,
    restore_entries_outcomes,
    restore_entry_outcome,
    set_entry_pinned,
    trash_batch,
    trash_entry_size,
    trash_max_age,
    trash_max_bytes,
    trash_max_entries,
    trash_root,
    trash_size,
    undo_last_outcomes,
    verify_trash,
)
from skill_bridge.validator import validate_skill
from skill_bridge.watch import git_sources, watch_from_config, watch_roots

console = Console()
OK = "[green]OK[/green]"
WARN = "[yellow]![/yellow]"
ARROW = "->"

ACTION_STYLES = {
    "import": "green",
    "update": "cyan",
    "overwrite": "yellow",
    "skip": "dim",
    "error": "red",
}


def _format_bytes(count: int) -> str:
    """Human size for a cache report: bytes, then KiB, MiB or GiB."""
    if count < 1024:
        return f"{count} B"
    value = float(count)
    for unit in ("KiB", "MiB", "GiB"):
        value /= 1024
        if value < 1024 or unit == "GiB":
            return f"{value:.1f} {unit}"
    return f"{count} B"


def _parse_format(value: str) -> AgentFormat:
    """Harness id or alias -> AgentFormat, as a clean CLI error when unknown."""
    try:
        return AgentFormat.from_string(value)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc


def _print_warning(message: str) -> None:
    """Say one warning, keeping its own square brackets on screen.

    A conversion warning starts with a ``[warning]`` or ``[error]`` level, and
    Rich would read that as a markup tag and drop it; the text is escaped so the
    level the warning came with shows.
    """
    console.print(f"  {WARN} {escape(message)}")


def _print_refusals(exc: ExistingCopyError | ExistingCopiesError) -> None:
    """Print every copy a run may not replace, one red line each."""
    for line in str(exc).splitlines():
        console.print(f"[red]{escape(line)}[/red]")


def _print_results(results, *, show_path: bool = True, dry_run: bool = False) -> None:
    for r in results:
        if r.skipped:
            # A refused copy wrote nothing, so there is no path worth naming.
            console.print(
                f"[dim]-[/dim] {escape(r.skill_name)} "
                f"{ARROW} {r.target_format.value} "
                "[dim](skipped)[/dim]"
            )
        else:
            loc = f" ({escape(str(r.output_dir))})" if show_path else ""
            mark = "[cyan]would[/cyan]" if dry_run else OK
            console.print(
                f"{mark} {escape(r.skill_name)} {ARROW} {r.target_format.value}{loc}"
            )
            if r.replaced is not None:
                console.print(f"    [yellow]replaced {escape(r.replaced)}[/yellow]")
        for w in r.warnings:
            _print_warning(w)


def _print_plan(plan: ConversionPlan, *, force: bool) -> int:
    """Say one planned conversion the way a dry run reports it; count its files.

    A copy already where the conversion would land is named with what a real
    run would do to it: refresh it, or need --force because it is somebody's
    work. That is the refusal a run gives, shown before anything is written.
    """
    console.print(
        f"[cyan]would[/cyan] {escape(plan.skill_name)} {ARROW} "
        f"{plan.target_format.value} ({escape(str(plan.output_dir))})"
    )
    existing = plan.existing
    if existing is not None:
        if not existing.generated:
            _print_warning(
                "a hand-written skill is already there; "
                + (
                    "converting replaces it (--force)"
                    if force
                    else "converting needs --force to replace it"
                )
            )
        elif existing.edited:
            _print_warning(
                "the copy there was edited by hand; "
                + (
                    "converting replaces those edits (--force)"
                    if force
                    else "converting needs --force to replace those edits"
                )
            )
        else:
            console.print("    [dim]replaces the copy converted there[/dim]")
    for name in plan.files:
        # One name per line: a copy with references/ or a script is several
        # files, and a real run writes all of them.
        console.print(f"    [dim]{escape(name.as_posix())}[/dim]")
    for w in plan.warnings:
        _print_warning(w)
    return len(plan.files)


def _print_dry_run(plans: list[ConversionPlan], *, force: bool) -> None:
    """List planned copies and stop, the way `convert --dry-run` does."""
    files = sum(_print_plan(plan, force=force) for plan in plans)
    console.print(
        f"\n[bold]Would write {files} file(s) in {len(plans)} skill(s)[/bold]\n"
        "[dim]Dry run: nothing written. Re-run without --dry-run to write it.[/dim]"
    )


def _print_removals(
    plan: RemovalPlan,
    removed: list[RemovalItem],
    *,
    dry_run: bool,
    action: str,
    dry_run_action: str,
) -> None:
    """Report a prune/uninstall: what went (or would go), and what stayed."""
    verb = dry_run_action if dry_run else action
    removed_by_path = {os.path.realpath(item.skill_dir): item for item in removed}
    for item in plan.items:
        console.print(
            f"[red]{verb:<13}[/] {escape(item.skill_name)} "
            f"({item.target_format.value}) [dim]{escape(item.reason)}[/dim]"
        )
        removed_item = removed_by_path.get(os.path.realpath(item.skill_dir))
        if not dry_run and removed_item is not None and removed_item.trash_id:
            console.print(f"    [dim]trash {escape(removed_item.trash_id)}[/dim]")
    if plan.kept_native and action == "remove":
        console.print(
            f"[dim]Left {len(plan.kept_native)} hand-written skill(s) alone.[/dim]"
        )
    if plan.pending:
        console.print(
            f"{WARN} {len(plan.pending)} copy(ies) wait for a repository that is "
            "not checked out; run skill-bridge fetch before pruning."
        )
    if not plan.items:
        console.print("[dim]Nothing to remove.[/dim]")
        return
    if dry_run:
        console.print(
            f"\n[bold]Would {action} {len(plan.items)} skill(s)[/bold]. "
            "Re-run without --dry-run to remove them."
        )
    else:
        console.print(f"\n[bold]{action.capitalize()}d {len(removed)} skill(s)[/bold]")
        kept = len(plan.items) - len(removed)
        if kept:
            console.print(
                f"{WARN} {kept} skill(s) changed while planning and were kept"
            )
        if removed:
            console.print(
                "[dim]Removed copies are kept in the trash. "
                "Run skill-bridge restore to list or put them back.[/dim]"
            )


DOCTOR_SECTIONS = (
    (
        UNFETCHED,
        "Not fetched",
        "skill-bridge fetch checks these repositories out",
        "bright_black",
    ),
    (STALE, "Source gone", "skill-bridge sync --prune removes these", "red"),
    (
        UNREADABLE,
        "Source cannot be read",
        "fix the source's SKILL.md; --fix leaves these copies alone",
        "bright_red",
    ),
    (
        CONFLICTED,
        "Unresolved merge conflicts",
        "skill-bridge conflicts lists and resolves these",
        "bright_red",
    ),
    (OUT_OF_SYNC, "Out of sync", "--fix refreshes these from their source", "yellow"),
    (
        OUTDATED,
        "Converted by an older skill-bridge",
        "sync re-converts these",
        "blue",
    ),
    (
        EDITED,
        "Edited by hand",
        "--fix leaves these alone: sync would overwrite",
        "magenta",
    ),
    (LOSSY, "Lossy fields", "kept in metadata.skill-bridge.extra", "cyan"),
)


def _print_doctor(report: DoctorReport) -> None:
    """Group findings by kind, each section next to the command that fixes it."""
    for kind, title, hint, colour in DOCTOR_SECTIONS:
        findings = report.of_kind(kind)
        if not findings:
            continue
        console.print(f"\n[bold]{title}[/bold] [dim]({hint})[/dim]")
        for finding in findings:
            console.print(
                f"  [{colour}]{escape(finding.skill_name)}[/{colour}] "
                f"({finding.target_format.value}) "
                f"[dim]{escape(finding.detail)}[/dim]"
            )
    unfetched = len(report.of_kind(UNFETCHED))
    unreadable = len(report.of_kind(UNREADABLE))
    stale = len(report.of_kind(STALE))
    conflicted = len(report.of_kind(CONFLICTED))
    behind = len(report.of_kind(OUT_OF_SYNC))
    outdated = len(report.of_kind(OUTDATED))
    edited = len(report.of_kind(EDITED))
    lossy = len(report.of_kind(LOSSY))
    console.print()
    if report.clean:
        console.print(
            f"{OK} {report.checked} generated copy(ies) checked, nothing to fix."
        )
        return
    parts = [
        f"{stale} stale",
        f"{behind} out of sync",
        f"{outdated} outdated",
        f"{edited} edited",
        f"{lossy} lossy",
    ]
    if conflicted:
        # Named only when it happened, like `not fetched`: a merge conflict is
        # rare enough that a zero about it is noise on every other run.
        parts.insert(0, f"{conflicted} conflicted")
    if unreadable:
        # Named only when it happened, like `not fetched`: an unreadable source
        # is rare enough that a zero about it is noise on every other run.
        parts.insert(0, f"{unreadable} unreadable")
    if unfetched:
        # Named only when it happened: a machine that has every checkout does
        # not need a zero about a state it is not in.
        parts.insert(0, f"{unfetched} not fetched")
    console.print(
        f"[bold]Checked {report.checked} generated copy(ies):[/bold] "
        + ", ".join(parts)
    )


def _print_diff(lines: list[str]) -> None:
    """Colour a unified diff, leaving its text exactly as the file has it.

    ``markup=False`` on purpose: a skill's own prose can contain square
    brackets, and a diff is the one place where the text has to survive intact.
    """
    for line in lines:
        if line.startswith(("--- ", "+++ ")):
            style = "bold"
        elif line.startswith("@@"):
            style = "cyan"
        elif line.startswith("+"):
            style = "green"
        elif line.startswith("-"):
            style = "red"
        else:
            style = None
        console.print(line, style=style, markup=False, highlight=False)


def _print_repair(result: RepairResult, after: DoctorReport) -> None:
    """Say what --fix changed, and whether the profile is drift-free now."""
    console.print()
    if result.touched:
        console.print(
            f"[bold]Fixed[/bold] {result.pruned} stale, {result.refreshed} out of sync"
            f"[dim] ({result.conversions} conversion(s))[/dim]"
        )
    if result.edited:
        console.print(
            f"{WARN} Left {result.edited} hand-edited copy(ies) alone; "
            "run sync to regenerate one deliberately."
        )
    if result.lossy:
        console.print(
            f"[dim]Left {result.lossy} lossy finding(s) alone: "
            "no conversion restores them.[/dim]"
        )
    if after.of_kind(OUTDATED):
        console.print(
            f"[dim]{len(after.of_kind(OUTDATED))} copy(ies) came from an older "
            "skill-bridge; sync re-converts them.[/dim]"
        )
    if after.drift:
        console.print(
            f"{WARN} {len(after.drift)} drift finding(s) remain; run doctor to inspect."
        )
    else:
        console.print(f"{OK} No drift left.")


def _print_adopt(report: AdoptReport, *, dry_run: bool = False) -> None:
    if not report.items:
        console.print("[yellow]No skills found in any other harness.[/yellow]")
        console.print(
            "Author or install skills somewhere, or pick sources explicitly: "
            "skill-bridge adopt --to <harness> --from <harness>"
        )
        return

    for item in report.items:
        style = ACTION_STYLES.get(item.action, "white")
        console.print(
            f"[{style}]{item.action:<9}[/] {escape(item.skill_name)} "
            f"({item.source_format.value}) {ARROW} {report.target_format.value}"
        )
        if item.reason:
            console.print(f"          [dim]{escape(item.reason)}[/dim]")
        for w in item.warnings:
            _print_warning(w)

    counts = Counter(item.action for item in report.items)
    verb = "Would import" if dry_run else "Imported"
    console.print(
        f"\n[bold]{verb}[/bold] {len(report.selected())} skill(s) into "
        f"[cyan]{report.target_format.value}[/cyan] "
        f"({escape(str(report.target_root))})\n"
        f"  import={counts['import']} update={counts['update']} "
        f"overwrite={counts['overwrite']} skip={counts['skip']} error={counts['error']}"
    )
    if dry_run:
        console.print("[dim]Dry run: nothing written. Re-run without --dry-run.[/dim]")


class _MainGroup(click.Group):
    """Report a busy lock as a usage error, not as a traceback."""

    def invoke(self, ctx: click.Context) -> object:
        try:
            return super().invoke(ctx)
        except LockTimeout as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_MainGroup)
@click.version_option(package_name="skill-bridge", prog_name="skill-bridge")
def main() -> None:
    """Convert and sync agent skills across Claude Code, Hermes, Codex, Cursor, and every other harness."""


@main.command("list-formats")
def list_formats_cmd() -> None:
    """List supported target agent formats."""
    load_exporters()
    table = Table(title="Supported Agent Formats")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("Project path")
    table.add_column("Global path")
    table.add_column("Description")

    for exporter in sorted(all_exporters(), key=lambda e: e.format_id.value):
        fmt = exporter.format_id
        table.add_row(
            fmt.value,
            escape(exporter.display_name),
            escape(exporter.default_output_subdir),
            escape(str(global_skill_root(fmt))),
            escape(exporter.description),
        )
    console.print(table)


@main.command("detect")
@click.option(
    "--scope",
    type=click.Choice(["global", "project", "both"]),
    default="global",
    help="Where to look for harness skill directories",
)
def detect_cmd(scope: str) -> None:
    """Show every supported harness and whether its skill directory exists here."""
    load_exporters()
    scopes = ["global", "project"] if scope == "both" else [scope]
    installed: dict[AgentFormat, tuple[Path, str]] = {}
    for one_scope in scopes:
        for fmt, path in detect_installed_agents(scope=one_scope).items():
            installed.setdefault(fmt, (path, one_scope))
    counts: dict[str, int] = {}

    table = Table(title="Agent harnesses on this machine")
    table.add_column("ID", style="cyan")
    table.add_column("Name")
    table.add_column("Skill directory")
    table.add_column("Status")
    table.add_column("Skills", justify="right")

    for exporter in sorted(all_exporters(), key=lambda e: e.format_id.value):
        fmt = exporter.format_id
        if fmt is AgentFormat.GENERIC:
            continue
        found = fmt in installed
        if found:
            path, found_scope = installed[fmt]
            key = str(path)
            if key not in counts:
                counts[key] = len(find_skills(path))
            count = str(counts[key])
            status = "[green]detected[/green]"
            if scope == "both":
                status += f" [dim]({found_scope})[/dim]"
        else:
            path = resolve_skill_path(fmt, scope=scopes[0])
            count = "-"
            status = "[dim]not found[/dim]"
        table.add_row(
            fmt.value,
            escape(exporter.display_name),
            escape(str(path)),
            status,
            count,
        )
    console.print(table)

    detected = sorted(fmt.value for fmt in installed)
    if not detected:
        console.print(
            "[yellow]No harness skill directories found.[/yellow] "
            "Create one (or run a harness once), then: skill-bridge install --harness <id>"
        )
        return
    console.print(
        f"[bold]{len(detected)} harness(es) detected:[/bold] {', '.join(detected)}"
    )
    for target in detected:
        others = [d for d in detected if d != target]
        if others:
            console.print(
                f"  Import other harnesses into {target}: "
                f"[cyan]skill-bridge adopt --to {escape(target)}[/cyan]"
            )
            break


@main.command("init")
@click.option(
    "--source",
    "source_format",
    default="claude-code",
    help="Primary agent you author skills in",
)
@click.option(
    "--target",
    "targets",
    multiple=True,
    default=("hermes", "codex", "cursor"),
    help="Agents to sync to (repeatable)",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(path_type=Path),
    default=None,
    help="Config file path",
)
@click.option("--force", is_flag=True, help="Overwrite existing config")
def init_cmd(
    source_format: str,
    targets: tuple[str, ...],
    output: Path | None,
    force: bool,
) -> None:
    """Create skill-bridge.yaml for one-command sync and watch."""
    out_path = output or Path.cwd() / DEFAULT_CONFIG_NAME
    if out_path.exists() and not force:
        console.print(
            f"[red]Config exists: {escape(str(out_path))}[/red]  "
            "Use --force to overwrite"
        )
        raise SystemExit(1)

    src = _parse_format(source_format)
    tgts = [_parse_format(t) for t in targets]
    config = init_config_interactive(source_format=src, target_formats=tgts)
    saved = save_config(config, out_path)

    console.print(f"{OK} Wrote {escape(str(saved))}")
    console.print("\n[bold]Profile 'default':[/bold]")
    source = config.profiles["default"].source
    console.print(f"  source: {source.format.value} -> {escape(str(source.path))}")
    for t in config.profiles["default"].targets:
        console.print(f"  target: {t.format.value} -> {escape(str(t.path))}")
    console.print("\nNext steps:")
    console.print("  skill-bridge sync          # one-shot sync")
    console.print("  skill-bridge watch         # live sync on file changes")
    console.print("  skill-bridge adopt --to hermes   # import every other harness")


def _can_prompt() -> bool:
    """Whether asking a question is safe: a real terminal, not a pipe or CI."""
    try:
        return sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


def _prompt_for_harness(
    detected: dict[AgentFormat, Path],
    *,
    question: str = "Install into which harness?",
) -> list[AgentFormat]:
    """Numbered picker for the harnesses installed here; 'all' picks every one."""
    ordered = sorted(detected, key=lambda fmt: fmt.value)
    all_choice = len(ordered) + 1

    console.print("[bold]Several harnesses are installed here.[/bold]")
    for index, fmt in enumerate(ordered, 1):
        console.print(f"  {index}. {fmt.value:<12} {escape(str(detected[fmt]))}")
    console.print(f"  {all_choice}. all of them")

    while True:
        raw = click.prompt(question, default="1", show_default=False)
        answer = str(raw).strip().lower()
        if answer in {"a", "all", "*"}:
            return ordered
        if answer.isdigit():
            number = int(answer)
            if number == all_choice:
                return ordered
            if 1 <= number <= len(ordered):
                return [ordered[number - 1]]
        console.print(f"[yellow]Enter a number 1-{all_choice}, or 'all'.[/yellow]")


def _unique_roots(
    targets: list[AgentFormat], scope: str, to_path: Path | None
) -> list[tuple[AgentFormat, Path]]:
    """Target roots, one per real directory (Codex and Amp share .agents/skills)."""
    roots: list[tuple[AgentFormat, Path]] = []
    seen: set[str] = set()
    for fmt in targets:
        root = resolve_skill_path(fmt, scope=scope, override=to_path)
        key = os.path.realpath(root)
        if key in seen:
            continue
        seen.add(key)
        roots.append((fmt, root))
    return roots


def _existing_auto_import(path: Path) -> BridgeConfig | None:
    """The config at ``path`` if it already has an 'auto-import' profile."""
    if not path.is_file():
        return None
    try:
        cfg = load_config(path)
    except (OSError, ValueError, yaml.YAMLError):
        # Unreadable configs are never rewritten without --force.
        return None
    return cfg if "auto-import" in cfg.profiles else None


def _detected_harnesses(scopes: list[str]) -> dict[AgentFormat, Path]:
    """Harness skill directories found in any of ``scopes`` (global wins)."""
    found: dict[AgentFormat, Path] = {}
    for one_scope in scopes:
        for fmt, path in detect_installed_agents(scope=one_scope).items():
            found.setdefault(fmt, path)
    return found


def _resolve_install_targets(
    harness: str | None,
    all_harnesses: bool,
    config_path: Path | None,
    scopes: list[str] | None = None,
    *,
    prompt: str = "Install into which harness?",
) -> list[AgentFormat]:
    """Which harness(es) to install into: explicit, detected, picked or --all."""
    if harness and all_harnesses:
        raise click.UsageError("Use --harness or --all, not both")
    if harness:
        return [_parse_format(harness)]

    scopes = scopes or ["global"]
    detected = _detected_harnesses(scopes)
    if all_harnesses:
        if not detected:
            console.print(
                "[red]No harness skill directories found.[/red] "
                "Create one (or run a harness once), then try again."
            )
            raise SystemExit(1)
        return sorted(detected, key=lambda fmt: fmt.value)

    if len(detected) == 1:
        return [next(iter(detected))]

    if len(detected) > 1 and _can_prompt():
        return _prompt_for_harness(detected, question=prompt)

    for candidate in (config_path, Path.cwd() / DEFAULT_CONFIG_NAME):
        if candidate and candidate.is_file():
            try:
                profile = load_config(candidate).get_profile(None)
            except (FileNotFoundError, KeyError, ValueError):
                continue
            if profile.targets:
                return [profile.targets[0].format]

    listing = (
        "\n".join(
            f"  {fmt.value:<12} {escape(str(path))}"
            for fmt, path in sorted(detected.items(), key=lambda kv: kv[0].value)
        )
        or "  (none found)"
    )
    console.print("[red]Could not tell which harness you are installing into.[/red]")
    console.print(
        f"Harness skill directories found ({' + '.join(scopes)}):\n" + listing
    )
    console.print("\nRe-run with --harness <id>, or install into every one with --all")
    raise SystemExit(1)


@main.command("install")
@click.option(
    "-H",
    "--harness",
    default=None,
    help="Harness you are installing into (e.g. hermes, cursor)",
)
@click.option(
    "--all",
    "all_harnesses",
    is_flag=True,
    help="Install into every harness detected on this machine",
)
@click.option(
    "--from",
    "from_formats",
    multiple=True,
    help="Only import from these harnesses (repeatable)",
)
@click.option(
    "--scope", type=click.Choice(["global", "project", "both"]), default="global"
)
@click.option(
    "--to-path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the target skills directory",
)
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite existing config and native (hand-written) skills",
)
@click.option("--dry-run", is_flag=True, help="Show what would be imported")
@click.option("--no-sync", is_flag=True, help="Write config only, import nothing yet")
@click.option("--no-validate", is_flag=True, help="Skip validation warnings")
@click.option(
    "-c", "--config", "config_path", type=click.Path(path_type=Path), default=None
)
def install_cmd(
    harness: str | None,
    all_harnesses: bool,
    from_formats: tuple[str, ...],
    scope: str,
    to_path: Path | None,
    force: bool,
    dry_run: bool,
    no_sync: bool,
    no_validate: bool,
    config_path: Path | None,
) -> None:
    """Install into your harness: convert skills meant for every other harness.

    Detects the other agent harnesses on this machine and makes their skills work
    in yours. With no --harness it uses the only detected harness, or asks you
    to pick when several are installed (--all installs into every one). Writes an
    'auto-import' profile so `skill-bridge sync` keeps them up to date.
    """
    load_exporters()
    resolved_scopes = (
        ["global", "project"]
        if scope == "both"
        else ["project" if scope == "project" else "global"]
    )
    targets = _resolve_install_targets(
        harness, all_harnesses, config_path, resolved_scopes
    )
    if to_path and len(targets) > 1:
        raise click.UsageError("--to-path needs a single target; use --harness")

    roots: list[tuple[AgentFormat, Path, str]] = []
    seen_roots: set[str] = set()
    shared = 0
    for one_scope in resolved_scopes:
        scoped = _unique_roots(targets, one_scope, to_path)
        shared = max(shared, len(targets) - len(scoped))
        for fmt, root in scoped:
            key = os.path.realpath(root)
            if key in seen_roots:
                continue
            seen_roots.add(key)
            roots.append((fmt, root, one_scope))
    if shared:
        console.print(
            f"[dim]{shared} harness(es) share a skill directory; "
            "installing into each directory once[/dim]"
        )

    if len(roots) == 1:
        console.print(f"[bold]Harness:[/bold] {roots[0][0].value}")
        console.print(f"[bold]Skills go to:[/bold] {escape(str(roots[0][1]))}")
    else:
        console.print(
            f"[bold]Harnesses:[/bold] {', '.join(fmt.value for fmt in targets)}"
        )
        if scope == "both":
            console.print(f"[bold]Scopes:[/bold] {', '.join(resolved_scopes)}")

    sources = [_parse_format(f) for f in from_formats]
    cfg_out = config_path or Path.cwd() / DEFAULT_CONFIG_NAME
    existing = _existing_auto_import(cfg_out)
    if dry_run:
        console.print(f"[dim]Dry run: would write {escape(str(cfg_out))}[/dim]")
    elif cfg_out.exists() and not force and existing is None:
        # Never rewrite a config we do not understand, but say what it means.
        destinations = " and ".join(str(root) for _, root, _ in roots)
        console.print(
            f"{WARN} Keeping {escape(str(cfg_out))}: it has no readable "
            "'auto-import' profile, so sync and watch will not follow "
            f"{escape(destinations)}."
        )
        console.print("[dim]Re-run with --force to replace the config.[/dim]")
    elif existing is not None and not force:
        cfg = update_auto_import_config(
            existing,
            targets,
            from_formats=sources or None,
            scope=scope,
            target_path=to_path,
            replace_targets=not all_harnesses,
        )
        saved = save_config(cfg, cfg_out)
        console.print(f"{OK} Updated {escape(str(saved))} (profile 'auto-import')")
    else:
        cfg = auto_import_config(
            targets,
            from_formats=sources or None,
            scope=scope,
            target_path=to_path,
        )
        saved = save_config(cfg, cfg_out)
        console.print(f"{OK} Wrote {escape(str(saved))} (profile 'auto-import')")

    if no_sync:
        console.print("\nNext: skill-bridge sync")
        return

    failed = False
    with trash_batch(lock_paths=[lock_path(cfg_out)]):
        for target, target_root, write_scope in roots:
            if len(roots) > 1:
                console.print(f"\n[bold]Harness:[/bold] {target.value}")
                console.print(f"[bold]Skills go to:[/bold] {escape(str(target_root))}")
            try:
                report = run_adopt(
                    target,
                    from_formats=sources or None,
                    scope=write_scope,
                    target_path=to_path,
                    force=force,
                    validate=not no_validate,
                    dry_run=dry_run,
                    trash_action="install",
                )
            except DuplicateDestinationsError as exc:
                _print_refusals(exc)
                raise SystemExit(1) from exc
            _print_adopt(report, dry_run=dry_run)
            if report.clashes:
                _print_refusals(DuplicateDestinationsError(report.clashes))
                raise SystemExit(1)
            if report.count(ACTION_ERROR):
                failed = True
    if failed:
        raise SystemExit(1)
    if not dry_run:
        console.print(
            "\nKeep it current: [cyan]skill-bridge sync[/cyan] or [cyan]skill-bridge watch[/cyan]"
        )


def _read_add_config(cfg_path: Path) -> BridgeConfig | None:
    """The config `add` will extend, or None when no file is there yet."""
    if not cfg_path.exists():
        return None
    return load_config(cfg_path)


def _print_added_profile(profile: SyncProfile) -> None:
    """Show where the new profile reads and where it writes."""
    source = profile.sources[0] if profile.sources else profile.source
    if source is not None:
        console.print(f"  [bold]source:[/bold] {escape(source.describe())}")
    for target in profile.targets:
        console.print(
            f"  [bold]target:[/bold] {target.format.value} {ARROW} "
            f"{escape(str(target.path))}"
        )


def _print_add_sync(results, *, dry_run: bool) -> None:
    """Print the conversions of `add`'s first sync, and their count."""
    _print_results(results, dry_run=dry_run)
    skipped = sum(1 for result in results if result.skipped)
    verb = "Would sync" if dry_run else "Synced"
    summary = f"[bold]{verb} {len(results) - skipped} conversion(s)[/bold]"
    if skipped:
        summary += f" [dim]({skipped} skipped)[/dim]"
    console.print(f"\n{summary}")


@main.command("add")
@click.argument("url")
@click.option(
    "--ref",
    default=None,
    help="Branch, tag or commit to read (default: the repository's default branch)",
)
@click.option(
    "--path",
    "repo_path",
    default=None,
    metavar="PATH",
    help="Folder inside the repository that holds the skills",
)
@click.option(
    "--format",
    "source_format",
    default=None,
    help="Format of the skills in the repository (default: inferred, or openagents)",
)
@click.option(
    "--target",
    "target_formats",
    multiple=True,
    help="Harness to sync the skills into (repeatable)",
)
@click.option(
    "--all",
    "all_harnesses",
    is_flag=True,
    help="Sync into every harness detected on this machine",
)
@click.option(
    "--scope",
    type=click.Choice(["global", "project", "both"]),
    default="global",
    help="Where to write the target skills",
)
@click.option(
    "--to-path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the target skills directory (one target only)",
)
@click.option(
    "--profile",
    "profile_name",
    default=None,
    help="Profile name (default: the repository name)",
)
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Config file path",
)
@click.option(
    "--token-env",
    default=None,
    metavar="NAME",
    help="Environment variable that holds the repository token",
)
@click.option(
    "--token-user",
    default=None,
    metavar="USER",
    help="Username to send with the token, for hosts that need one",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what add would write and sync; write no config or skill",
)
@click.option(
    "--no-sync",
    is_flag=True,
    help="Write the profile only; do not sync yet",
)
@click.option(
    "--force", is_flag=True, help="Replace an existing profile of the same name"
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding the profile or checkout lock",
)
def add_cmd(
    url: str,
    ref: str | None,
    repo_path: str | None,
    source_format: str | None,
    target_formats: tuple[str, ...],
    all_harnesses: bool,
    scope: str,
    to_path: Path | None,
    profile_name: str | None,
    config_path: Path | None,
    token_env: str | None,
    token_user: str | None,
    dry_run: bool,
    no_sync: bool,
    force: bool,
    lock_timeout: float,
) -> None:
    """Connect a git skills repository and sync it to your harnesses.

    Fetches the repository, finds its SKILL.md folders, writes a profile to
    skill-bridge.yaml, and runs the first sync. The profile name defaults to
    the repository name; other profiles and the default profile stay as they
    are. The source format is inferred from the skills and their folder, with
    openagents as the fallback; --format names it instead. With no --target,
    add picks a harness the same way install does, and --all uses every one
    detected here. A profile with the same name is kept unless --force is
    passed; --dry-run writes no config or skill.
    """
    if target_formats and all_harnesses:
        raise click.UsageError("Use --target or --all, not both")
    if token_user is not None and not token_env:
        raise click.UsageError("--token-user only makes sense beside --token-env")
    if profile_name is not None:
        profile_name = profile_name.strip()
        if not profile_name:
            raise click.UsageError("--profile needs a name")

    explicit_format = _parse_format(source_format) if source_format else None
    requested_targets = [_parse_format(fmt) for fmt in target_formats]
    if to_path and len(requested_targets) > 1:
        raise click.UsageError("--to-path needs a single target; use --target")
    resolved_scopes = ["global", "project"] if scope == "both" else [scope]
    chosen_targets = (
        requested_targets
        if requested_targets
        else _resolve_install_targets(
            None,
            all_harnesses,
            config_path,
            resolved_scopes,
            prompt="Sync into which harness?",
        )
    )
    if to_path and len(chosen_targets) > 1:
        raise click.UsageError(
            "--to-path needs a single target; use --target <harness>"
        )

    cfg_path = config_path or Path.cwd() / DEFAULT_CONFIG_NAME
    try:
        existing_cfg = _read_add_config(cfg_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    try:
        git = GitSource.parse(
            url,
            ref=ref,
            subdir=repo_path,
            token_env=token_env,
            token_user=token_user,
        )
    except (RemoteError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc
    name = profile_name or repo_slug(git.url)
    if existing_cfg is not None and name in existing_cfg.profiles and not force:
        console.print(
            f"[red]Profile '{escape(name)}' already exists in "
            f"{escape(str(cfg_path))}.[/red] Use --profile NAME to add another "
            "profile, or --force to replace it."
        )
        raise SystemExit(1)

    console.print(f"[cyan]Fetching[/cyan] {escape(git.label)}")
    try:
        root = checkout(
            git,
            refresh=True,
            on_failure="fail",
            lock_wait=lock_timeout,
        )
    except RemoteError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc
    try:
        layout = discover_repository(root, label=git.label)
    except AddError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    source = source_with_subdir(git, layout.subdir) if repo_path is None else git
    chosen_format = explicit_format or layout.source_format
    targets_list = target_locations(
        chosen_targets,
        scope=scope,
        target_path=to_path,
    )
    total_targets = len(chosen_targets) * len(resolved_scopes)
    shared = total_targets - len(targets_list)
    where = source.subdir or "repository root"
    console.print(
        f"Found {len(layout.skills)} skill(s) in {escape(where)}: "
        f"{escape(', '.join(layout.names))}"
    )
    console.print(f"[bold]Source format:[/bold] {chosen_format.value}")
    if shared > 0:
        console.print(
            f"[dim]{shared} target(s) share a skill directory; writing there once[/dim]"
        )
    profile = profile_for_repository(name, source, chosen_format, targets_list)

    if dry_run:
        cfg = existing_cfg or BridgeConfig(profiles={}, default_profile=name)
        try:
            add_profile(cfg, profile, force=force)
        except AddError as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        console.print(
            f"[cyan]Dry run:[/cyan] would write {escape(str(cfg_path))} "
            f"(profile '{escape(name)}')"
        )
        _print_added_profile(profile)
        if no_sync:
            console.print("[dim]Dry run: nothing written.[/dim]")
            return
        try:
            results = sync_profile(profile, dry_run=True, allow_fetch=False)
        except DuplicateDestinationsError as exc:
            _print_refusals(exc)
            raise SystemExit(1) from exc
        except (FileNotFoundError, RemoteError, ValueError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        _print_add_sync(results, dry_run=True)
        console.print(
            "\n[dim]Dry run: nothing written. Re-run without --dry-run to add it.[/dim]"
        )
        return

    with exclusive_run(lock_path(cfg_path), wait=lock_timeout):
        try:
            current = _read_add_config(cfg_path)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        cfg = current or BridgeConfig(profiles={}, default_profile=name)
        try:
            add_profile(cfg, profile, force=force)
        except AddError as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        saved = save_config(cfg, cfg_path)
        console.print(f"{OK} Wrote {escape(str(saved))} (profile '{escape(name)}')")
        _print_added_profile(profile)
        if no_sync:
            console.print(f"\nNext: skill-bridge sync --profile {escape(name)}")
            return
        try:
            results = run_sync(
                profile_name=name,
                config_path=cfg_path,
                allow_fetch=False,
                lock_wait=lock_timeout,
            )
        except DuplicateDestinationsError as exc:
            _print_refusals(exc)
            raise SystemExit(1) from exc
        except (FileNotFoundError, RemoteError, ValueError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        _print_add_sync(results, dry_run=False)

    console.print(
        f"\nKeep it current: [cyan]skill-bridge sync --profile {escape(name)}[/cyan]"
    )
    console.print(
        f"Follow it live: [cyan]skill-bridge watch --profile {escape(name)} "
        "--fetch-interval 60[/cyan]"
    )


def _uninstall_profile_locks(
    locations: list[SkillLocation], config_path: Path | None
) -> list[Path]:
    """Profile locks for the configs that own ``locations``, or the resolved one."""
    configs = config_files_for_targets(locations, config=config_path)
    if configs:
        return [lock_path(path) for path in configs]
    # Fall back to the config sync would read, or the working directory when no
    # config can be read, so entries still record a shared profile lock.
    resolved_config = config_path
    try:
        resolved_config = load_config(config_path).config_path or config_path
    except (OSError, ValueError, yaml.YAMLError):
        pass
    return [lock_path(resolved_config if resolved_config else None)]


@main.command("uninstall")
@click.option("-H", "--harness", default=None, help="Harness to clean (e.g. hermes)")
@click.option(
    "--all",
    "all_harnesses",
    is_flag=True,
    help="Clean every harness detected on this machine",
)
@click.option(
    "--scope", type=click.Choice(["global", "project", "both"]), default="global"
)
@click.option(
    "--to-path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the target skills directory",
)
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Config to update (default: the one sync would read)",
)
@click.option(
    "--stale-only",
    is_flag=True,
    help="Only copies whose source was deleted or renamed",
)
@click.option(
    "--dry-run", is_flag=True, help="Report what would be removed, change nothing"
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding the profile lock",
)
def uninstall_cmd(
    harness: str | None,
    all_harnesses: bool,
    scope: str,
    to_path: Path | None,
    config_path: Path | None,
    stale_only: bool,
    dry_run: bool,
    lock_timeout: float,
) -> None:
    """Remove the skills skill-bridge created in a harness.

    Copies carry a .skill-bridge.json marker, so skills the harness authored
    itself are left alone. --stale-only deletes just the copies whose source
    was deleted or renamed (the same set `sync --prune` removes).
    """
    load_exporters()
    if bool(harness) == bool(all_harnesses):
        raise click.UsageError("Use --harness <id> or --all, not both")
    if to_path and all_harnesses:
        raise click.UsageError("--to-path needs a single target; use --harness")

    scopes = ["global", "project"] if scope == "both" else [scope]
    if harness:
        targets = [_parse_format(harness)]
    else:
        detected = _detected_harnesses(scopes)
        if not detected:
            console.print(
                "[yellow]No harness skill directories found.[/yellow] "
                "Nothing to uninstall."
            )
            return
        targets = sorted(detected, key=lambda fmt: fmt.value)

    locations: list[SkillLocation] = []
    seen: set[str] = set()
    for one_scope in scopes:
        for fmt, root in _unique_roots(targets, one_scope, to_path):
            key = os.path.realpath(root)
            if key in seen:
                continue
            seen.add(key)
            locations.append(
                SkillLocation(
                    format=fmt,
                    path=root,
                    scope="custom" if to_path else one_scope,
                )
            )

    console.print(f"[bold]Harness:[/bold] {', '.join(fmt.value for fmt in targets)}")
    missing = [loc for loc in locations if not loc.path.is_dir()]
    for loc in locations:
        state = "" if loc.path.is_dir() else " [dim](not found)[/dim]"
        console.print(f"[bold]Skills in:[/bold] {escape(str(loc.path))}{state}")
    if len(missing) == len(locations):
        return

    existing = [loc for loc in locations if loc.path.is_dir()]
    if dry_run:
        plan = plan_removals(existing, stale_only=stale_only, action="uninstall")
        console.print()
        _print_removals(
            plan,
            [],
            dry_run=True,
            action="remove",
            dry_run_action="would remove",
        )
        return

    profile_locks = _uninstall_profile_locks(existing, config_path)
    removed = []
    forgotten = None
    with (
        exclusive_locks(profile_locks, wait=lock_timeout) as locks,
        trash_batch(lock_paths=locks),
    ):
        # Plan and read config snapshots under the lock, so a restore or undo
        # that just finished cannot leave the plan or snapshots stale.
        plan = plan_removals(existing, stale_only=stale_only, action="uninstall")
        snapshots: list[tuple[Path, str]] = []
        if not stale_only and plan.items:
            planned_roots = {os.path.realpath(item.target_root) for item in plan.items}
            snapshots = config_snapshots_for(
                [
                    loc
                    for loc in existing
                    if os.path.realpath(loc.path) in planned_roots
                ],
                config=config_path,
            )
        removed = apply_removals(plan.items, config_snapshots=snapshots)
        # Deleting the copies is only half the job: the profile that produced
        # them would put every one back on the next sync. A --stale-only run
        # leaves the target alone, because that harness is still meant to
        # receive skills.
        if removed and not stale_only:
            emptied = {os.path.realpath(item.target_root) for item in removed}
            forgotten = forget_targets(
                [loc for loc in existing if os.path.realpath(loc.path) in emptied],
                config=config_path,
            )
    console.print()
    _print_removals(
        plan,
        removed,
        dry_run=False,
        action="remove",
        dry_run_action="would remove",
    )

    if forgotten is not None:
        for path in forgotten.deleted:
            console.print(
                f"[dim]Deleted {escape(str(path))}: no profile targets "
                "it any more.[/dim]"
            )
        for path in forgotten.updated:
            console.print(
                f"[dim]Dropped the uninstalled target from {escape(str(path))}.[/dim]"
            )


def _load_profile_for_remove(
    config_path: Path | None, profile_name: str
) -> tuple[BridgeConfig, SyncProfile]:
    """Load the config and named profile, or exit with a clear message."""
    try:
        cfg = load_config(config_path)
        return cfg, cfg.get_profile(profile_name)
    except KeyError as exc:
        message = str(exc.args[0]) if exc.args else str(exc)
        console.print(f"[red]{escape(message)}[/red]")
        raise SystemExit(1) from exc
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc


def _profile_removal_locations(
    cfg: BridgeConfig, profile: SyncProfile
) -> list[SkillLocation]:
    """Targets only this profile writes to, so another profile keeps its copies."""
    other_targets = {
        os.path.realpath(target.path)
        for name, other in cfg.profiles.items()
        if name != profile.name
        for target in other.targets
    }
    return [
        target
        for target in profile.targets
        if os.path.realpath(target.path) not in other_targets
    ]


@main.command("remove")
@click.argument("profile_name")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Config to update (default: the one sync would read)",
)
@click.option(
    "--trash-copies",
    is_flag=True,
    help="Move generated copies in this profile's targets to the trash",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be removed, change nothing",
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding the profile lock",
)
def remove_cmd(
    profile_name: str,
    config_path: Path | None,
    trash_copies: bool,
    dry_run: bool,
    lock_timeout: float,
) -> None:
    """Remove a profile from the config, optionally trashing its copies."""
    cfg, profile = _load_profile_for_remove(config_path, profile_name)
    cfg_path = cfg.config_path or config_path or Path.cwd() / DEFAULT_CONFIG_NAME
    if dry_run:
        locations = _profile_removal_locations(cfg, profile)
        plan = (
            plan_removals(locations, stale_only=False, action="remove")
            if trash_copies and locations
            else None
        )
        console.print(
            f"[cyan]Would remove[/cyan] profile '{escape(profile.name)}' "
            f"from {escape(str(cfg_path))}"
        )
        if plan is not None:
            _print_removals(
                plan,
                [],
                dry_run=True,
                action="remove",
                dry_run_action="would remove",
            )
        return

    with exclusive_run(lock_path(cfg_path), wait=lock_timeout):
        # Re-read under the lock, so the removal acts on the current config.
        cfg, profile = _load_profile_for_remove(cfg_path, profile_name)
        locations = _profile_removal_locations(cfg, profile)
        plan = None
        removed = []
        if trash_copies and locations:
            plan = plan_removals(locations, stale_only=False, action="remove")
            snapshots = (
                [(cfg_path, cfg_path.read_text(encoding="utf-8"))]
                if cfg_path.is_file()
                else []
            )
            with trash_batch(lock_paths=[lock_path(cfg_path)]):
                removed = apply_removals(plan.items, config_snapshots=snapshots)

        del cfg.profiles[profile.name]
        if cfg.profiles:
            if cfg.default_profile not in cfg.profiles:
                cfg.default_profile = next(iter(cfg.profiles))
            save_config(cfg, cfg_path)
            console.print(
                f"{OK} Removed profile '{escape(profile.name)}' "
                f"from {escape(str(cfg_path))}"
            )
        else:
            cfg_path.unlink()
            console.print(
                f"{OK} Removed profile '{escape(profile.name)}' and deleted "
                f"{escape(str(cfg_path))}"
            )
            if cfg_path.parent.name == ".skill-bridge" and not any(
                cfg_path.parent.iterdir()
            ):
                cfg_path.parent.rmdir()
        if plan is not None:
            _print_removals(
                plan,
                removed,
                dry_run=False,
                action="remove",
                dry_run_action="would remove",
            )


def _trash_error(exc: TrashError, *, as_json: bool) -> SystemExit:
    if as_json:
        click.echo(str(exc), err=True)
    else:
        console.print(f"[red]{escape(str(exc))}[/red]")
    return SystemExit(1)


def _echo_trash_document(
    entries: list[TrashEntry],
    *,
    dry_run: bool,
    action: str,
    restored: list[Path | None] | None = None,
    replaced: list[tuple[TrashEntry, ...]] | None = None,
    previews: list[RestorePreview] | None = None,
    usage: tuple[int, int, int] | None = None,
    over_limit: bool = False,
    include_size: bool = False,
    damaged: list[DamagedEntry] | None = None,
) -> None:
    """Print one machine-readable trash report.

    ``usage`` is the used size, size limit and entry limit, added to the
    summary of a trash list report.
    """
    rows: list[dict[str, object]] = []
    for index, entry in enumerate(entries):
        row = entry.to_dict()
        if include_size:
            row["size-bytes"] = trash_entry_size(entry)
        if is_protected_entry(entry):
            row["protected"] = True
        if previews is not None:
            preview = previews[index]
            row["would-replace"] = preview.replace
            row["would-write-configs"] = [str(path) for path in preview.configs]
            row["would-save-to-trash"] = [str(path) for path in preview.saved]
        if restored is not None:
            row["restored-path"] = (
                str(restored[index]) if restored[index] is not None else None
            )
        if replaced is not None:
            row["replaced"] = [item.id for item in replaced[index]]
        rows.append(row)
    summary: dict[str, object] = {"entries": len(rows)}
    if usage is not None:
        size_bytes, max_bytes, max_entries = usage
        summary["size-bytes"] = size_bytes
        summary["max-bytes"] = max_bytes
        summary["max-entries"] = max_entries
        summary["over-limit"] = over_limit
    document: dict[str, object] = {
        "report-version": 1,
        "dry-run": dry_run,
        "action": action,
        "entries": rows,
        "summary": summary,
    }
    if damaged is not None:
        document["damaged-entries"] = [
            {"id": item.id, "reason": item.reason} for item in damaged
        ]
    click.echo(json.dumps(document, indent=2))


def _print_restore_dry_run(previews: list[RestorePreview]) -> None:
    for preview in previews:
        entry = preview.entry
        console.print(
            f"[cyan]would restore[/cyan] {escape(entry.skill_name)} "
            f"({escape(entry.target_format)}) "
            f"[dim]{escape(str(preview.path))}[/dim]"
        )
        if preview.replace:
            console.print(
                f"    [yellow]would replace[/yellow] {escape(str(preview.path))} "
                "[dim](the old copy is saved in the trash first)[/dim]"
            )
        for config_path in preview.configs:
            note = (
                " (the old text is saved in the trash first)"
                if config_path in preview.saved
                else ""
            )
            console.print(
                f"    [dim]would write config {escape(str(config_path))}{note}[/dim]"
            )
    console.print(
        f"\n[bold]Would restore {len(previews)} copy(ies)[/bold]. "
        "Dry run: nothing restored."
    )


def _print_restore_outcomes(outcomes: list[RestoreOutcome]) -> None:
    for outcome in outcomes:
        entry = outcome.entry
        console.print(
            f"{OK} restored {escape(entry.skill_name)} "
            f"({escape(entry.target_format)}): {escape(str(outcome.path))}"
        )
        for saved in outcome.replaced:
            console.print(
                f"    [dim]saved what it replaced in the trash: "
                f"{escape(saved.id)}[/dim]"
            )
    console.print(f"\n[bold]Restored {len(outcomes)} copy(ies)[/bold]")


def _trash_marker(entry: TrashEntry) -> str:
    """The short mark `trash list` and `trash prune --dry-run` print."""
    if entry.pinned:
        return " [yellow]pinned[/yellow]"
    if is_protected_entry(entry):
        return " [yellow]protected[/yellow]"
    return ""


def _filter_trash_entries(
    entries: list[TrashEntry],
    *,
    skill: str | None,
    action: str | None,
    older_than: timedelta | None,
) -> list[TrashEntry]:
    """Entries that match the optional trash list filters."""
    cutoff = datetime.now(timezone.utc) - older_than if older_than is not None else None
    filtered: list[TrashEntry] = []
    for entry in entries:
        if skill is not None and entry.skill_name != skill:
            continue
        if action is not None and entry.action != action:
            continue
        if cutoff is not None:
            try:
                when = datetime.fromisoformat(entry.trashed_at)
            except ValueError:
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when >= cutoff:
                continue
        filtered.append(entry)
    return filtered


def _print_trash(
    root: Path,
    *,
    as_json: bool = False,
    skill: str | None = None,
    action: str | None = None,
    older_than: timedelta | None = None,
) -> None:
    """List every copy kept in the trash, with the id to restore it."""
    all_entries = list_trash()
    size = trash_size(all_entries)
    max_size = trash_max_bytes()
    max_count = trash_max_entries()
    over_limit = size > max_size or len(all_entries) > max_count
    damaged = list_damaged_trash()
    entries = _filter_trash_entries(
        all_entries, skill=skill, action=action, older_than=older_than
    )
    filtered = skill is not None or action is not None or older_than is not None
    if as_json:
        _echo_trash_document(
            entries,
            dry_run=False,
            action="list",
            usage=(size, max_size, max_count),
            over_limit=over_limit,
            include_size=True,
            damaged=damaged,
        )
        return
    console.print(f"[bold]Trash:[/bold] {escape(str(root))}")
    console.print(
        f"[dim]Using {_format_bytes(size)} of {_format_bytes(max_size)}, "
        f"{len(all_entries)} of {max_count} entries.[/dim]"
    )
    if over_limit:
        console.print(
            f"{WARN} Trash is over its limit. "
            "Protected or pinned copies can keep it over."
        )
    if not entries and not damaged:
        if filtered:
            console.print("[dim]No entries match the filter.[/dim]")
        else:
            console.print("[dim]Trash is empty.[/dim]")
        return
    for entry in entries:
        marker = (
            "  " + _trash_marker(entry).strip() if is_protected_entry(entry) else ""
        )
        console.print(
            f"  [cyan]{escape(entry.id)}[/cyan]  "
            f"{escape(entry.skill_name)} ({escape(entry.target_format)})  "
            f"[dim]{escape(entry.action)}  {escape(entry.reason)}  "
            f"{escape(entry.trashed_at)}[/dim]{marker}"
        )
        console.print(
            f"    {escape(str(entry.original_path))}  "
            f"[dim]{_format_bytes(trash_entry_size(entry))}[/dim]"
        )
    for item in damaged:
        console.print(
            f"  [cyan]{escape(item.id)}[/cyan]  [yellow]damaged[/yellow]  "
            f"[dim]{escape(item.reason)}[/dim]"
        )
    shown = len(entries) + len(damaged)
    if filtered:
        console.print(
            f"\n[bold]{len(entries)} of {len(all_entries)} trashed copy(ies) "
            "match[/bold]. Run skill-bridge restore <id> to put one back."
        )
    else:
        console.print(
            f"\n[bold]{shown} trashed copy(ies)[/bold]. "
            "Run skill-bridge restore <id> to put one back."
        )


def _run_empty_trash(dry_run: bool, *, as_json: bool = False) -> None:
    """Remove every trash entry and report what went."""
    before = trash_size()
    removed = empty_trash(dry_run=dry_run)
    if as_json:
        _echo_trash_document(removed, dry_run=dry_run, action="empty")
        return
    if not removed:
        console.print("[dim]Trash is empty.[/dim]")
        return
    verb = "would remove" if dry_run else "removed"
    for entry in removed:
        console.print(
            f"[red]{verb:<12}[/] {escape(entry.skill_name)} "
            f"({escape(entry.target_format)}) [dim]{escape(entry.reason)}[/dim]"
        )
    if dry_run:
        console.print(
            f"\n[bold]Would empty {len(removed)} copy(ies), freeing "
            f"{_format_bytes(before)}[/bold]. Re-run without --dry-run to empty it."
        )
    else:
        freed = before - trash_size()
        console.print(
            f"\n[bold]Emptied {len(removed)} copy(ies), freeing "
            f"{_format_bytes(freed)}[/bold]"
        )


def _parse_prune_limits(
    max_size: str | None,
    older_than: str | None,
    max_entries: int | None,
) -> tuple[int, timedelta | None, int | None]:
    """Turn prune options into limits; no options means the automatic caps."""
    if max_size is None and older_than is None and max_entries is None:
        return trash_max_bytes(), trash_max_age(), trash_max_entries()
    limit = 2**63
    if max_size is not None:
        try:
            limit = parse_size(max_size)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="'--max-size'") from exc
    age = None
    if older_than is not None:
        try:
            age = parse_age(older_than)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="'--older-than'") from exc
    if max_entries is not None and max_entries < 0:
        raise click.BadParameter("must be zero or more", param_hint="'--max-entries'")
    return limit, age, max_entries


def _run_prune_trash(
    max_size: str | None,
    older_than: str | None,
    max_entries: int | None,
    dry_run: bool,
    *,
    as_json: bool = False,
    force: bool = False,
) -> None:
    """Remove old, extra or oversized trash entries."""
    limit, age, entry_limit = _parse_prune_limits(max_size, older_than, max_entries)
    before = trash_size()
    try:
        removed = prune_trash(
            max_bytes=limit,
            max_entries=entry_limit,
            older_than=age,
            dry_run=dry_run,
            allow_protected=force or dry_run,
        )
    except TrashError as exc:
        raise _trash_error(exc, as_json=as_json) from exc
    damaged = remove_damaged_trash(dry_run=dry_run)
    if as_json:
        _echo_trash_document(removed, dry_run=dry_run, action="prune", damaged=damaged)
        return
    if not removed and not damaged:
        console.print("[dim]Nothing to prune.[/dim]")
        return
    verb = "would remove" if dry_run else "removed"
    for entry in removed:
        marker = _trash_marker(entry) if dry_run and is_protected_entry(entry) else ""
        console.print(
            f"[red]{verb:<12}[/] {escape(entry.skill_name)} "
            f"({escape(entry.target_format)}) [dim]{escape(entry.reason)}[/dim]{marker}"
        )
    for item in damaged:
        console.print(
            f"[red]{verb:<12}[/] [yellow]damaged[/yellow] {escape(item.id)} "
            f"[dim]{escape(item.reason)}[/dim]"
        )
    if dry_run:
        protected = [entry for entry in removed if is_protected_entry(entry)]
        if protected:
            console.print(
                f"\n[yellow]Warning:[/yellow] {len(protected)} protected "
                "copy(ies) would be removed. Re-run with --force to remove them."
            )
        freed = sum(trash_entry_size(entry) for entry in removed) + sum(
            damaged_entry_size(item) for item in damaged
        )
        total = len(removed) + len(damaged)
        console.print(
            f"\n[bold]Would remove {total} copy(ies), freeing "
            f"{_format_bytes(freed)}[/bold]. Re-run without --dry-run to prune."
        )
    else:
        freed = before - trash_size()
        total = len(removed) + len(damaged)
        console.print(
            f"\n[bold]Removed {total} copy(ies), freeing {_format_bytes(freed)}[/bold]"
        )


@main.command("restore")
@click.argument("entries", nargs=-1)
@click.option(
    "--all",
    "restore_all",
    is_flag=True,
    help="Restore every copy in the trash",
)
@click.option(
    "--empty",
    "empty_all",
    is_flag=True,
    help="Remove every copy from the trash",
)
@click.option(
    "--max-size",
    "max_size",
    default=None,
    metavar="SIZE",
    help="Remove oldest copies until the trash fits SIZE (e.g. 100MB)",
)
@click.option(
    "--older-than",
    "older_than",
    default=None,
    metavar="AGE",
    help="Remove copies older than AGE (e.g. 30d)",
)
@click.option(
    "--max-entries",
    "max_entries",
    type=int,
    default=None,
    metavar="N",
    help="Keep at most N newest copies",
)
@click.option(
    "--to",
    "to_path",
    default=None,
    metavar="PATH",
    help="Put one restored copy at PATH instead of its original path",
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace a copy already at the original path, or prune protected copies",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be restored and replaced, change nothing",
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding the profile lock",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def restore_cmd(
    entries: tuple[str, ...],
    restore_all: bool,
    empty_all: bool,
    max_size: str | None,
    older_than: str | None,
    max_entries: int | None,
    to_path: str | None,
    force: bool,
    dry_run: bool,
    lock_timeout: float,
    as_json: bool,
) -> None:
    """List trashed copies, put them back, or clean the trash.

    With no entry, lists the trash. Name one or more entry ids (or a unique
    prefix) to restore them, or pass --all to restore every entry. A copy
    already at the original path is kept unless --force is passed; --force
    saves the copy and any config file it replaces in the trash first. --empty
    removes every entry, and --max-size, --older-than and --max-entries remove
    old, extra or oversized entries. A cleanup prune refuses to remove protected
    hand-written skills and config snapshots unless --force is passed. --dry-run
    shows what would be restored, replaced, written to config and saved in the
    trash first, without changing anything.
    """
    cleanup = bool(max_size) or bool(older_than) or max_entries is not None
    if entries:
        for enabled, option in (
            (restore_all, "--all"),
            (empty_all, "--empty"),
            (bool(max_size), "--max-size"),
            (bool(older_than), "--older-than"),
            (max_entries is not None, "--max-entries"),
        ):
            if enabled:
                raise click.UsageError(f"Use {option} or entry ids, not both")
    if (restore_all or empty_all) and (cleanup or (restore_all and empty_all)):
        raise click.UsageError(
            "Use one of --all, --empty or --max-size (also --older-than, --max-entries)"
        )
    if to_path is not None and (
        restore_all or empty_all or cleanup or len(entries) != 1
    ):
        raise click.UsageError("Use --to with one entry id, not --all or cleanup")
    if empty_all:
        _run_empty_trash(dry_run, as_json=as_json)
        return
    if max_size or older_than or max_entries is not None:
        _run_prune_trash(
            max_size, older_than, max_entries, dry_run, as_json=as_json, force=force
        )
        return
    root = trash_root()
    if not entries and not restore_all:
        _print_trash(root, as_json=as_json)
        return
    try:
        if restore_all:
            selected = list_trash()
            if not selected:
                if as_json:
                    _echo_trash_document(
                        [],
                        dry_run=dry_run,
                        action="restore",
                        restored=[],
                        replaced=[],
                    )
                else:
                    console.print("Trash is empty.")
                return
        else:
            selected = []
            seen: set[str] = set()
            for identifier in entries:
                entry = find_entry(identifier)
                if entry.id not in seen:
                    seen.add(entry.id)
                    selected.append(entry)
        destination = (
            Path(os.path.abspath(os.path.expanduser(to_path)))
            if to_path is not None
            else None
        )
        if dry_run:
            previews = preview_restore_entries(
                selected,
                force=force,
                lock_wait=lock_timeout,
                destination=destination,
            )
            if as_json:
                _echo_trash_document(
                    selected,
                    dry_run=True,
                    action="restore",
                    restored=[None] * len(selected),
                    replaced=[() for _ in selected],
                    previews=previews,
                )
                return
            _print_restore_dry_run(previews)
            return
        if destination is not None:
            outcomes = [
                restore_entry_outcome(
                    selected[0],
                    force=force,
                    lock_wait=lock_timeout,
                    destination=destination,
                )
            ]
        else:
            outcomes = restore_entries_outcomes(
                selected, force=force, lock_wait=lock_timeout
            )
    except TrashError as exc:
        raise _trash_error(exc, as_json=as_json) from exc
    if as_json:
        _echo_trash_document(
            selected,
            dry_run=False,
            action="restore",
            restored=[outcome.path for outcome in outcomes],
            replaced=[outcome.replaced for outcome in outcomes],
        )
        return
    _print_restore_outcomes(outcomes)


@main.command("undo")
@click.option(
    "--force",
    is_flag=True,
    help="Replace a copy already at the original path",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be restored and replaced, change nothing",
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding the profile lock",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def undo_cmd(force: bool, dry_run: bool, lock_timeout: float, as_json: bool) -> None:
    """Restore the copies saved by the most recent operation."""
    if dry_run:
        try:
            previews = preview_undo_last(force=force, lock_wait=lock_timeout)
        except TrashError as exc:
            raise _trash_error(exc, as_json=as_json) from exc
        if as_json:
            _echo_trash_document(
                [preview.entry for preview in previews],
                dry_run=True,
                action="undo",
                restored=[None] * len(previews),
                replaced=[() for _ in previews],
                previews=previews,
            )
            return
        _print_restore_dry_run(previews)
        return
    try:
        outcomes = undo_last_outcomes(force=force, lock_wait=lock_timeout)
    except TrashError as exc:
        raise _trash_error(exc, as_json=as_json) from exc
    selected = [outcome.entry for outcome in outcomes]
    if as_json:
        _echo_trash_document(
            selected,
            dry_run=False,
            action="undo",
            restored=[outcome.path for outcome in outcomes],
            replaced=[outcome.replaced for outcome in outcomes],
        )
        return
    _print_restore_outcomes(outcomes)


@main.group("trash")
def trash_group() -> None:
    """Inspect and clean the recoverable trash."""


@trash_group.command("list")
@click.option(
    "--skill", "skill", default=None, metavar="NAME", help="Show entries for one skill"
)
@click.option(
    "--action",
    "action",
    default=None,
    metavar="ACTION",
    help="Show entries saved by one action",
)
@click.option(
    "--older-than",
    "older_than",
    default=None,
    metavar="AGE",
    help="Show entries older than AGE (e.g. 30d)",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def trash_list_cmd(
    skill: str | None,
    action: str | None,
    older_than: str | None,
    as_json: bool,
) -> None:
    """List trashed copies."""
    age = None
    if older_than is not None:
        try:
            age = parse_age(older_than)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="'--older-than'") from exc
    _print_trash(
        trash_root(),
        as_json=as_json,
        skill=skill,
        action=action,
        older_than=age,
    )


@trash_group.command("empty")
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be removed, change nothing",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def trash_empty_cmd(dry_run: bool, as_json: bool) -> None:
    """Remove every copy from the trash."""
    _run_empty_trash(dry_run, as_json=as_json)


def _set_pins(identifiers: tuple[str, ...], pinned: bool, *, as_json: bool) -> None:
    """Pin or unpin several trash entries and report each one."""
    verb = "pinned" if pinned else "unpinned"
    try:
        selected = [find_entry(identifier) for identifier in identifiers]
        updated = [set_entry_pinned(entry.id, pinned) for entry in selected]
    except TrashError as exc:
        raise _trash_error(exc, as_json=as_json) from exc
    if as_json:
        _echo_trash_document(updated, dry_run=False, action=verb)
        return
    for entry in updated:
        console.print(
            f"{OK} {verb} {escape(entry.id)}: {escape(entry.skill_name)} "
            f"({escape(entry.target_format)})"
        )


@trash_group.command("pin")
@click.argument("entries", nargs=-1, required=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def trash_pin_cmd(entries: tuple[str, ...], as_json: bool) -> None:
    """Keep trashed copies safe from pruning."""
    _set_pins(entries, True, as_json=as_json)


@trash_group.command("unpin")
@click.argument("entries", nargs=-1, required=True)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def trash_unpin_cmd(entries: tuple[str, ...], as_json: bool) -> None:
    """Let pruning remove pinned trashed copies again."""
    _set_pins(entries, False, as_json=as_json)


@trash_group.command("remove")
@click.argument("entry")
@click.option("--force", is_flag=True, help="Also remove a protected or pinned copy")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def trash_remove_cmd(entry: str, force: bool, as_json: bool) -> None:
    """Remove one copy from the trash."""
    try:
        removed = remove_entry(entry, force=force)
    except TrashError as exc:
        raise _trash_error(exc, as_json=as_json) from exc
    if as_json:
        _echo_trash_document([removed], dry_run=False, action="remove")
        return
    console.print(
        f"{OK} removed {escape(removed.id)}: {escape(removed.skill_name)} "
        f"({escape(removed.target_format)})"
    )


@trash_group.command("verify")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def trash_verify_cmd(as_json: bool) -> None:
    """Check that every trashed copy is complete and readable."""
    checked, problems = verify_trash()
    if as_json:
        click.echo(
            json.dumps(
                {
                    "report-version": 1,
                    "ok": not problems,
                    "checked": checked,
                    "problems": [
                        {
                            "id": problem.id,
                            "skill": problem.skill_name,
                            "message": problem.message,
                        }
                        for problem in problems
                    ],
                },
                indent=2,
            )
        )
    elif problems:
        for problem in problems:
            console.print(
                f"[red]damaged[/red] {escape(problem.id)} "
                f"({escape(problem.skill_name)}): {escape(problem.message)}"
            )
        console.print(
            f"\n[bold]{len(problems)} problem(s) in {checked} trashed copy(ies)[/bold]"
        )
    else:
        console.print(
            f"{OK} checked {checked} trashed copy(ies): all are complete and readable."
        )
    if problems:
        raise SystemExit(1)


@trash_group.command("prune")
@click.option(
    "--max-size",
    "max_size",
    default=None,
    metavar="SIZE",
    help="Remove oldest copies until the trash fits SIZE (default: the automatic cap)",
)
@click.option(
    "--older-than",
    "older_than",
    default=None,
    metavar="AGE",
    help="Remove copies older than AGE (e.g. 30d)",
)
@click.option(
    "--max-entries",
    "max_entries",
    type=int,
    default=None,
    metavar="N",
    help="Keep at most N newest copies",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be removed, change nothing",
)
@click.option(
    "--force",
    is_flag=True,
    help="Also remove protected hand-written or config copies",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def trash_prune_cmd(
    max_size: str | None,
    older_than: str | None,
    max_entries: int | None,
    dry_run: bool,
    force: bool,
    as_json: bool,
) -> None:
    """Remove old, extra or oversized copies from the trash."""
    _run_prune_trash(
        max_size, older_than, max_entries, dry_run, as_json=as_json, force=force
    )


def _source_label(prof: SyncProfile) -> str:
    """What a profile reads from, for the header `doctor` prints."""
    if prof.auto_sources:
        return "auto (every other detected harness)"
    locs = prof.sources or ([prof.source] if prof.source else [])
    return ", ".join(loc.describe() for loc in locs)


def _doctor_all_profiles(
    profiles: list[SyncProfile],
    *,
    config_path: Path | None,
    strict: bool,
    fix: bool,
    as_json: bool,
    lock_timeout: float,
) -> None:
    """Check every profile in the config, counting each copy once.

    Repairing is per profile, because `sync` and `sync --prune` take a profile
    name; the re-check afterwards runs over all of them again, so the totals
    describe the profile as it is now rather than as it was.
    """
    before = diagnose_profiles(profiles)
    repairs: dict[str, RepairResult] = {}
    after = before
    if fix:
        for name, report in before.items():
            if not report.drift:
                continue
            repairs[name] = repair(
                report,
                profile_name=name,
                config_path=config_path,
                lock_wait=lock_timeout,
            )
        if repairs:
            after = diagnose_profiles(profiles)

    if as_json:
        click.echo(
            json.dumps(profiles_to_dict(after, repair=repairs or None), indent=2)
        )
    else:
        by_name = {profile.name: profile for profile in profiles}
        for name, report in before.items():
            console.print(
                f"\n[bold]Profile:[/bold] {escape(name)}  "
                f"[bold]sources:[/bold] "
                f"{escape(_source_label(by_name[name]))}"
            )
            _print_doctor(report)
            if report.reused_from:
                shared = ", ".join(
                    sorted(escape(other) for other in report.reused_from)
                )
                console.print(
                    f"[dim]Copies shared with {shared} were already checked "
                    "there.[/dim]"
                )
            if name in repairs:
                _print_repair(repairs[name], after[name])
        if len(before) > 1:
            checked = sum(report.checked for report in after.values())
            drift = sum(len(report.drift) for report in after.values())
            console.print(
                f"\n[bold]All profiles:[/bold] {checked} copy(ies) checked, "
                f"{drift} with drift"
            )

    if strict and any(report.drift for report in after.values()):
        raise SystemExit(1)


@main.command("doctor")
@click.option("--profile", default=None, help="Profile name from skill-bridge.yaml")
@click.option(
    "--all-profiles",
    "all_profiles",
    is_flag=True,
    help="Check every profile in the config, not just one",
)
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(exists=True, path_type=Path),
    default=None,
)
@click.option(
    "--strict", is_flag=True, help="Exit 1 when a copy is stale or out of sync"
)
@click.option(
    "--fix", is_flag=True, help="Sync out-of-sync copies and prune stale ones"
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output for CI")
@click.option(
    "--schema",
    "show_schema",
    is_flag=True,
    help="Print the JSON Schema of the --json report and exit",
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="With --fix: seconds to wait for another run holding the profile lock",
)
def doctor_cmd(
    profile: str | None,
    all_profiles: bool,
    config_path: Path | None,
    strict: bool,
    fix: bool,
    as_json: bool,
    show_schema: bool,
    lock_timeout: float,
) -> None:
    """Report stale, out-of-sync and lossy copies in one pass.

    Stale copies are the ones `sync --prune` removes, and out-of-sync copies no
    longer match the fingerprints their marker recorded, which `sync` refreshes;
    --strict exits 1 for either, so CI can gate on drift. Lossy fields are the
    frontmatter a target cannot express, which conversion parks in
    metadata.skill-bridge.extra: they are inherent to the format pair, so they
    are reported but never fail --strict.

    A copy whose marker records an older skill-bridge than the one running is
    `outdated`: a converter fix since then has not reached it, even though its
    contents can be exactly what its source says. That makes it information
    rather than drift, so --strict does not fail on it and --fix does not touch
    it; `sync` is what re-converts the copy and records the running version.

    --fix applies the two repairable findings (through the same guarded paths
    as `sync --prune` and `sync`), then checks the profile again. Copies edited
    after they were written are reported but never refreshed, and lossy
    findings are left alone because no conversion can restore a value the
    target format has no field for.

    --schema prints the JSON Schema of the --json document and exits, without
    reading a profile: it describes the format, so it has to work in a checkout
    that has not installed anything yet. The report carries report-version, and
    the schema is what that number refers to.

    --all-profiles checks every profile in the config instead of one, and counts
    each copy once even when two profiles name the same folder. --json then
    carries a `profiles` summary and tags each finding with its profile, while
    the totals cover the whole run; --strict and --fix apply to every profile.
    """
    if show_schema:
        click.echo(json.dumps(report_schema(), indent=2))
        return

    if all_profiles and profile:
        console.print("[red]--all-profiles checks every profile; drop --profile.[/red]")
        raise SystemExit(1)

    load_exporters()
    selected: list[SyncProfile] = []
    prof: SyncProfile | None = None
    try:
        config = load_config(config_path)
        if all_profiles:
            selected = list(config.profiles.values())
            if not selected:
                raise KeyError("This config has no profiles to check.")
        else:
            prof = config.get_profile(profile)
    except KeyError as exc:
        message = str(exc.args[0]) if exc.args else str(exc)
        console.print(f"[red]{escape(message)}[/red]")
        raise SystemExit(1) from exc
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    if prof is None:
        _doctor_all_profiles(
            selected,
            config_path=config_path,
            strict=strict,
            fix=fix,
            as_json=as_json,
            lock_timeout=lock_timeout,
        )
        return

    if not as_json:
        console.print(
            f"[bold]Profile:[/bold] {escape(prof.name)}  "
            f"[bold]sources:[/bold] {escape(_source_label(prof))}"
        )

    report = diagnose(prof.targets)
    repair_result = None
    after = report
    if fix and report.drift:
        repair_result = repair(
            report,
            profile_name=profile,
            config_path=config_path,
            lock_wait=lock_timeout,
        )
        after = diagnose(prof.targets)

    if as_json:
        # Nothing but the document on stdout, so `| jq` and CI parsers work.
        click.echo(
            json.dumps(
                report_to_dict(after, profile=prof.name, repair=repair_result),
                indent=2,
            )
        )
    else:
        _print_doctor(report)
        if repair_result is not None:
            _print_repair(repair_result, after)

    if strict and after.drift:
        raise SystemExit(1)


@main.command("accept")
@click.option("--profile", default=None, help="Profile name from skill-bridge.yaml")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(exists=True, path_type=Path),
    default=None,
)
@click.option("--skill", "skill_name", default=None, help="Accept only this skill")
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding the profile lock",
)
def accept_cmd(
    profile: str | None,
    config_path: Path | None,
    skill_name: str | None,
    lock_timeout: float,
) -> None:
    """Bless hand-edited copies so doctor stops reporting them as drift.

    `doctor` never overwrites a copy whose contents no longer match what it
    wrote, because that would throw away work. This is the other answer: keep
    the edit and make it the baseline. The marker's fingerprints are rewritten
    to what the copy and its source are now, and the copy is recorded as
    carrying local changes, so a later source edit is reported for a decision
    instead of being refreshed over the top of yours.
    """
    load_exporters()
    try:
        config = load_config(config_path)
        prof = config.get_profile(profile)
    except KeyError as exc:
        message = str(exc.args[0]) if exc.args else str(exc)
        console.print(f"[red]{escape(message)}[/red]")
        raise SystemExit(1) from exc
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    report = diagnose(prof.targets)
    result = accept_edits(
        report,
        profile_name=profile,
        config_path=config_path,
        skill_name=skill_name,
        lock_wait=lock_timeout,
    )
    if not result.accepted:
        console.print("Nothing to accept.")
        return

    for finding in result.accepted:
        console.print(
            f"{OK} accepted {escape(finding.skill_name)} "
            f"({finding.target_format.value}): "
            f"{escape(str(finding.skill_dir))}"
        )
    console.print(f"\n[bold]Accepted {len(result.accepted)} copy(ies)[/bold]")


def _print_conflicts(copies: list[ConflictedCopy]) -> None:
    """List each conflicted copy with the files and harness sides."""
    console.print("[bold]Unresolved merge conflicts[/bold]")
    for copy in copies:
        console.print(
            f"\n  [bright_red]{escape(copy.skill_name)}[/bright_red] "
            f"({copy.target_format.value}) "
            f"[dim]{escape(str(copy.skill_dir))}[/dim]"
        )
        for entry in copy.files:
            sides = "; ".join(f"{ours} vs {theirs}" for ours, theirs in entry.sides)
            if not sides:
                sides = "sides unknown"
            console.print(
                f"    {escape(entry.name)} "
                f"(line {escape(str(entry.line))}): {escape(sides)}"
            )
    skills = len({copy.skill_name for copy in copies})
    console.print(
        f"\n[bold]{len(copies)} conflicted copy(ies)[/bold] in {skills} skill(s). "
        "Choose a side with --keep <harness> or --keep-merge, or edit the "
        "markers out and use --accept."
    )


@main.command("conflicts")
@click.option("--profile", default=None, help="Profile name from skill-bridge.yaml")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(exists=True, path_type=Path),
    default=None,
)
@click.option("--skill", "skill_name", default=None, help="Only this skill")
@click.option(
    "--keep",
    "keep_harness",
    default=None,
    metavar="HARNESS",
    help="Keep this harness's side of every conflict, then accept the copy",
)
@click.option(
    "--keep-merge",
    is_flag=True,
    help="Keep both sides of every conflict, then accept the copy",
)
@click.option(
    "--accept",
    "accept_result",
    is_flag=True,
    help="Accept copies whose conflict markers were removed by hand",
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding the profile lock",
)
def conflicts_cmd(
    profile: str | None,
    config_path: Path | None,
    skill_name: str | None,
    keep_harness: str | None,
    keep_merge: bool,
    accept_result: bool,
    lock_timeout: float,
) -> None:
    """List unresolved merge conflicts, or settle them.

    With no option, lists every generated copy that still holds conflict
    markers, with each file and the harnesses that disagree there. `--keep
    <harness>` keeps that harness's side of every conflict, `--keep-merge`
    keeps both sides, and `--accept` blesses a copy whose markers were removed
    by hand. A resolved copy is accepted, so doctor stops reporting it and the
    next sync carries it to the other harnesses.
    """
    if sum(bool(value) for value in (keep_harness, keep_merge, accept_result)) > 1:
        raise click.UsageError("Use one of --keep, --keep-merge or --accept")
    keep = _parse_format(keep_harness).value if keep_harness is not None else None
    try:
        config = load_config(config_path)
        prof = config.get_profile(profile)
    except KeyError as exc:
        message = str(exc.args[0]) if exc.args else str(exc)
        console.print(f"[red]{escape(message)}[/red]")
        raise SystemExit(1) from exc
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    locations = prof.targets
    config_lock = lock_path(config.config_path)
    if keep is not None or keep_merge:
        with exclusive_run(config_lock, wait=lock_timeout):
            copies = find_conflicts(locations, skill_name=skill_name)
            if not copies:
                console.print("Nothing to resolve.")
                return
            try:
                with trash_batch(lock_paths=[config_lock]):
                    resolved = apply_resolution(
                        copies, keep=keep, keep_merge=keep_merge
                    )
            except ConflictResolutionError as exc:
                console.print(f"[red]{escape(str(exc))}[/red]")
                raise SystemExit(1) from exc
        for copy in resolved:
            choice = "kept both sides" if keep_merge else f"kept {keep}"
            console.print(
                f"{OK} resolved {escape(copy.skill_name)} "
                f"({copy.target_format.value}): {escape(choice)} "
                f"[dim]{escape(str(copy.skill_dir))}[/dim]"
            )
        console.print(f"\n[bold]Resolved {len(resolved)} copy(ies)[/bold]")
        console.print(
            "[dim]Previous copies are kept in the trash. "
            "Run skill-bridge restore to list or put them back.[/dim]"
        )
        return

    if accept_result:
        with exclusive_run(config_lock, wait=lock_timeout):
            blockers = find_conflicts(locations, skill_name=skill_name)
            if blockers:
                _print_conflicts(blockers)
                console.print(
                    "[red]Markers are still present; resolve them before "
                    "accepting.[/red]"
                )
                raise SystemExit(1)
            pending = find_pending_accepts(locations, skill_name=skill_name)
            if not pending:
                console.print("Nothing to accept.")
                return
            accepted = accept_pending(pending)
        for item in accepted:
            console.print(
                f"{OK} accepted {escape(item.skill_name)} "
                f"({item.target_format.value}): "
                f"{escape(str(item.skill_dir))}"
            )
        console.print(f"\n[bold]Accepted {len(accepted)} copy(ies)[/bold]")
        return

    copies = find_conflicts(locations, skill_name=skill_name)
    if not copies:
        console.print("No merge conflicts.")
        return
    _print_conflicts(copies)


@main.command("annotate")
@click.option(
    "--report",
    default=None,
    help="doctor, lint or validate --json document to read, '-' for stdin "
    "(default: run the check)",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["github", "sarif"]),
    default="github",
    show_default=True,
    help="github: workflow commands for CI logs; sarif: a SARIF 2.1.0 log",
)
@click.option("--profile", default=None, help="Profile name from skill-bridge.yaml")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(exists=True, path_type=Path),
    default=None,
)
def annotate_cmd(
    report: str | None,
    output_format: str,
    profile: str | None,
    config_path: Path | None,
) -> None:
    """Publish each finding to CI, as GitHub annotations or a SARIF log.

    Reads a `doctor --json` document with --report (or '-' for stdin), or a
    `lint`/`validate --json` one, or runs the same check itself, and writes one
    workflow command per file that differs inside a copy: an error for drift a
    command can fix, a warning for a copy that needs a decision. Pointing at
    the file and line means a reviewer sees the annotation where the change
    belongs instead of on line 1, and a clean profile prints nothing at all.

    A check document's own `level` and `message` are used as they are: they
    are already about one rule in one copy, so `lossy` is a warning, exactly
    as `doctor` reports a field a harness cannot express.

    `--format sarif` writes the same findings as a SARIF 2.1.0 log for GitHub
    code scanning instead, one rule per kind and one result per file, so drift
    becomes an alert on the pull request and in the Security tab.

    A project that installs skill-bridge from pip can call this directly; it is
    the same writer our own CI uses.
    """
    if report is not None:
        try:
            raw = (
                sys.stdin.read()
                if report == "-"
                else Path(report).read_text(encoding="utf-8")
            )
            document = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise click.ClickException(f"not a skill-bridge report: {exc}") from exc
    else:
        load_exporters()
        try:
            config = load_config(config_path)
            prof = config.get_profile(profile)
        except KeyError as exc:
            message = str(exc.args[0]) if exc.args else str(exc)
            console.print(f"[red]{escape(message)}[/red]")
            raise SystemExit(1) from exc
        except (FileNotFoundError, ValueError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        document = report_to_dict(diagnose(prof.targets), profile=prof.name)

    if output_format == "sarif":
        click.echo(json.dumps(sarif_log(document), indent=2))
        return
    for line in annotation_lines(document):
        click.echo(line)


@main.command("diff")
@click.option("--skill", "skill_name", default=None, help="Only this skill")
@click.option("--profile", default=None, help="Profile name from skill-bridge.yaml")
@click.option(
    "-c",
    "--config",
    "config_path",
    type=click.Path(exists=True, path_type=Path),
    default=None,
)
def diff_cmd(
    skill_name: str | None, profile: str | None, config_path: Path | None
) -> None:
    """Show what a sync would change, without writing anything.

    Converts each source into a temporary directory and diffs the result against
    the copy that is installed, so a reviewer sees the exact lines a sync would
    add, change or remove — including the hand-written text it would overwrite
    in a copy that was edited. Copies whose source is gone are left out, since
    `sync --prune` is the answer for those, and the exit code is 0: this is a
    view, and `doctor --strict` is the check. The one exception is a --skill
    name that matches no copy: that is a typo, not a clean profile, so it exits
    1 and says so.
    """
    load_exporters()
    try:
        config = load_config(config_path)
        prof = config.get_profile(profile)
    except KeyError as exc:
        message = str(exc.args[0]) if exc.args else str(exc)
        console.print(f"[red]{escape(message)}[/red]")
        raise SystemExit(1) from exc
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    report = diff_profile(prof.targets, skill_name=skill_name)
    for problem in report.problems:
        console.print(f"{WARN} {escape(problem)}")
    if not report.diffs:
        if skill_name is not None and report.checked == 0:
            # "nothing to change" would read as a clean result for a name that
            # simply is not there, which is the one thing this must not do.
            console.print(
                f"{WARN} no generated copy named '{escape(skill_name)}' in "
                "this profile."
            )
            raise SystemExit(1)
        console.print(
            f"{OK} {report.checked} copy(ies) checked, sync would change nothing."
        )
        return
    _print_diff(render_diff(report))
    console.print(
        f"\n[bold]{report.files} file(s) in {len(report.diffs)} copy(ies) "
        "would change.[/bold] sync applies them."
    )


@main.command("adopt")
@click.option(
    "--to", "target_format", required=True, help="Harness to convert skills into"
)
@click.option(
    "--from",
    "from_formats",
    multiple=True,
    help="Only import from these harnesses (repeatable)",
)
@click.option(
    "--scope", type=click.Choice(["global", "project", "both"]), default="global"
)
@click.option(
    "--to-path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override the target skills directory",
)
@click.option(
    "--force", is_flag=True, help="Overwrite native (hand-written) skills in the target"
)
@click.option("--dry-run", is_flag=True, help="Show what would be imported")
@click.option("--no-validate", is_flag=True, help="Skip validation warnings")
def adopt_cmd(
    target_format: str,
    from_formats: tuple[str, ...],
    scope: str,
    to_path: Path | None,
    force: bool,
    dry_run: bool,
    no_validate: bool,
) -> None:
    """Import skills from every other harness into one harness.

    Examples:

      skill-bridge adopt --to hermes

      skill-bridge adopt --to cursor --from claude-code --from codex
    """
    load_exporters()
    target = _parse_format(target_format)
    try:
        report = run_adopt(
            target,
            from_formats=[_parse_format(f) for f in from_formats] or None,
            scope=scope,
            target_path=to_path,
            force=force,
            validate=not no_validate,
            dry_run=dry_run,
        )
    except DuplicateDestinationsError as exc:
        _print_refusals(exc)
        raise SystemExit(1) from exc
    console.print(f"[bold]Source harnesses scanned[/bold] {ARROW} {target.value}\n")
    _print_adopt(report, dry_run=dry_run)
    if report.clashes:
        _print_refusals(DuplicateDestinationsError(report.clashes))
        raise SystemExit(1)
    if report.count(ACTION_ERROR):
        # A skill that could not be read must not let CI pass on adopt.
        raise SystemExit(1)


@main.command("inspect")
@click.argument("source", type=click.Path(exists=True, file_okay=False, path_type=Path))
def inspect_cmd(source: Path) -> None:
    """Show parsed metadata for a skill directory."""
    try:
        bundle = load_skill(source)
    except (OSError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc
    console.print(f"[bold]Name:[/bold] {escape(bundle.name)}")
    console.print(f"[bold]Description:[/bold] {escape(bundle.description[:200])}...")
    console.print(f"[bold]Detected source:[/bold] {escape(str(bundle.source_format))}")
    dirs = ", ".join(escape(name) for name in bundle.supporting_dirs()) or ("(none)")
    console.print(f"[bold]Supporting dirs:[/bold] {dirs}")
    console.print(f"[bold]Body lines:[/bold] {len(bundle.body.splitlines())}")
    console.print(
        f"[bold]Converted by skill-bridge:[/bold] {is_bridge_generated(source)}"
    )
    keys = ", ".join(escape(str(key)) for key in bundle.frontmatter)
    console.print("\n[bold]Frontmatter keys:[/bold]", keys)


@main.command("validate")
@click.argument(
    "source",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    required=False,
)
@click.option(
    "--harness",
    default=None,
    help="Also check what converting into this harness would lose",
)
@click.option(
    "--fail-on-lossy", is_flag=True, help="Exit 1 when the --harness check finds losses"
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output for CI")
@click.option(
    "--schema",
    "show_schema",
    is_flag=True,
    help="Print the JSON Schema of the --json report and exit",
)
def validate_cmd(
    source: Path | None,
    harness: str | None,
    fail_on_lossy: bool,
    as_json: bool,
    show_schema: bool,
) -> None:
    """Validate a skill against the Agent Skills specification.

    A directory that holds several skills (an installed harness directory, or
    the converted-skills folder `convert` writes) is validated skill by skill:
    each line names the copy it is about, and the run fails when any of them
    is invalid, so CI can gate a whole import in one command.

    With --harness, also report fields that harness cannot express natively
    (they are parked in metadata for a later hop, but this harness will not
    honor them). --fail-on-lossy turns those into a failure, e.g. for CI.

    --json writes the same findings as a document instead of lines: each one
    names the copy, the file and the line of the field it is about, so CI can
    annotate the diff where it matters. --schema prints the JSON Schema of
    that document and needs no skill to read; the document starts with
    report-version, which is what that number refers to.
    """
    if show_schema:
        click.echo(json.dumps(checks.schema(), indent=2))
        return
    if source is None:
        raise click.UsageError("Missing argument 'SOURCE'.")
    if fail_on_lossy and not harness:
        raise click.UsageError("--fail-on-lossy needs --harness")

    skill_dirs = find_skills(source)
    if not skill_dirs:
        console.print(f"[red]No SKILL.md files found under {escape(str(source))}[/red]")
        raise SystemExit(1)
    # A path that is itself a skill keeps the one-line report it always had;
    # walking a tree names each copy, because a bare "ERROR description: ..."
    # among forty checks would not say which copy needs the fix.
    one = len(skill_dirs) == 1 and skill_dirs[0] == Path(source).resolve()

    target = None
    if harness:
        load_exporters()
        target = _parse_format(harness)

    invalid = 0
    failed = 0
    findings: list[dict[str, object]] = []
    for skill_dir in skill_dirs:
        try:
            bundle = load_skill(skill_dir)
        except (OSError, ValueError) as exc:
            # One unreadable skill is a finding about that copy, not a reason
            # to stop checking the rest of the tree.
            path_one, line = checks.locate(skill_dir, "parse")
            findings.append(
                checks.finding(
                    level=checks.ERROR,
                    rule="parse",
                    skill=skill_dir.name,
                    target=target.value if target else None,
                    path=skill_dir,
                    file=path_one,
                    line=line,
                    message=str(exc),
                )
            )
            invalid += 1
            failed += 1
            if not as_json:
                where = "" if one else f"{escape(skill_dir.name)}: "
                console.print(f"[red]ERROR[/] {where}parse: {escape(str(exc))}")
            continue
        report = validate_skill(bundle)
        where = "" if one else f"{escape(skill_dir.name)}: "
        if report.ok and not report.warnings():
            if not as_json:
                console.print(f"{OK} {where}Skill is valid")
        else:
            invalid += 0 if report.ok else 1
            for issue in report.issues:
                path, line = checks.locate(skill_dir, issue.field)
                findings.append(
                    checks.finding(
                        level=issue.level,
                        rule=issue.field,
                        skill=bundle.name,
                        target=target.value if target else None,
                        path=skill_dir,
                        file=path,
                        line=line,
                        message=issue.message,
                    )
                )
                if as_json:
                    continue
                color = "red" if issue.level == "error" else "yellow"
                console.print(
                    f"[{color}]{escape(issue.level.upper())}[/] "
                    f"{where}{escape(issue.field)}: {escape(issue.message)}"
                )
        lost: list[str] = []
        if target is not None:
            lost = lossy_fields(bundle.frontmatter, target)
            for field in lost:
                path, line = checks.locate(skill_dir, field)
                findings.append(
                    checks.finding(
                        level=checks.LOSSY,
                        rule=field,
                        skill=bundle.name,
                        target=target.value,
                        path=skill_dir,
                        file=path,
                        line=line,
                        message=(
                            f"{target.value} cannot express this natively; it is "
                            "parked in metadata.skill-bridge.extra for a later hop"
                        ),
                    )
                )
                if as_json:
                    continue
                console.print(
                    f"[yellow]LOSSY[/] {where}{escape(field)}: {target.value} "
                    "cannot express this natively; it is parked in "
                    "metadata.skill-bridge.extra for a later hop"
                )
            if not lost and one and not as_json:
                console.print(f"{OK} Nothing lost converting to {target.value}")
        # `failed` is the run's verdict, which the exit code repeats: an
        # invalid copy, or one that is only lossy when --fail-on-lossy makes
        # that a failure, so a job reading the document and one reading the
        # exit code never disagree.
        if not report.ok or (fail_on_lossy and lost):
            failed += 1

    if not one and not as_json:
        console.print(
            f"\n[bold]{len(skill_dirs)} skill(s) checked, {invalid} invalid[/bold]"
        )

    if as_json:
        click.echo(
            json.dumps(
                checks.document(
                    command="validate",
                    path=Path(source),
                    checked=len(skill_dirs),
                    failed=failed,
                    findings=findings,
                ),
                indent=2,
            )
        )

    if failed:
        raise SystemExit(1)


@main.command("lint")
@click.argument(
    "path",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    required=False,
)
@click.option(
    "--harness",
    default=None,
    help="Format the copy was written for (default: its marker)",
)
@click.option(
    "--matrix",
    "as_matrix",
    is_flag=True,
    help="Convert to every format and lint each result",
)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output for CI")
@click.option(
    "--schema",
    "show_schema",
    is_flag=True,
    help="Print the JSON Schema of the --json report and exit",
)
def lint_cmd(
    path: Path | None,
    harness: str | None,
    as_matrix: bool,
    as_json: bool,
    show_schema: bool,
) -> None:
    """Check a converted copy against the harness it was written for.

    `validate` asks whether a skill is valid Agent Skills; this asks whether
    the output is what one harness reads. A field only another harness
    understands is reported instead of silently ignored, `allowed-tools` must
    have the shape that harness documents (a list for Devin, a string
    elsewhere), Hermes needs its `## When to Use` section, and anything parked
    in metadata.skill-bridge.extra must be something the harness cannot
    express.

    The format comes from the copy's provenance marker, or from --harness.
    A directory that holds several copies is linted copy by copy against each
    one's own marker, naming every copy, so a whole converted folder is one
    command; --matrix still takes one skill directory, since it converts that
    skill into all 17 formats and lints each result, which is how the exporter
    matrix is checked end to end.

    --json writes the same findings as a document instead of lines: each one
    names the copy, the file and the line the issue is about, so CI can
    annotate the diff where it matters. --schema prints the JSON Schema of
    that document and needs no copy to read; the document starts with
    report-version, which is what that number refers to.
    """
    if show_schema:
        click.echo(json.dumps(checks.schema(), indent=2))
        return
    if path is None:
        raise click.UsageError("Missing argument 'PATH'.")
    if as_json and as_matrix:
        raise click.UsageError("--json reports a tree; drop --matrix")

    skill_dirs = find_skills(path)
    if not skill_dirs:
        console.print(f"[red]No SKILL.md files found under {escape(str(path))}[/red]")
        raise SystemExit(1)
    # A path that is itself a copy keeps the one-line report it always had;
    # walking a tree names each copy, because a bare "sections: ..." among
    # forty checks would not say which copy the harness will not read.
    one = len(skill_dirs) == 1 and skill_dirs[0] == Path(path).resolve()
    if as_matrix and not one:
        raise click.UsageError("--matrix converts one skill; pass a skill directory")

    if as_matrix:
        reports = lint_matrix(path)
        failed = 0
        for fmt, report in reports.items():
            errors, warnings = len(report.errors()), len(report.warnings())
            state = "ok" if report.ok else "failed"
            console.print(
                f"{state:<7}{fmt.value:<14}{errors} error(s), {warnings} warning(s)"
            )
            for issue in report.issues:
                color = "red" if issue.level == "error" else "yellow"
                console.print(
                    f"  [{color}]{issue.level}[/] [{escape(issue.rule)}] "
                    f"{escape(issue.message)}"
                )
            failed += 0 if report.ok else 1
        console.print(
            f"\n[bold]{len(reports)} format(s) checked, {failed} failed.[/bold]"
        )
        if failed:
            raise SystemExit(1)
        return

    failed = 0
    findings: list[dict[str, object]] = []
    for skill_dir in skill_dirs:
        label = escape(skill_dir.name)
        target = _lint_target(skill_dir, harness)
        if target is None:
            path_one, line = checks.locate(skill_dir, "marker")
            findings.append(
                checks.finding(
                    level=checks.ERROR,
                    rule="marker",
                    skill=skill_dir.name,
                    target=None,
                    path=skill_dir,
                    file=path_one,
                    line=line,
                    message=(
                        "no provenance marker; pass --harness with the format "
                        "this copy is for"
                    ),
                )
            )
            if not as_json:
                if one:
                    console.print(
                        "[red]No provenance marker here: pass --harness with "
                        "the format this copy is for.[/red]"
                    )
                else:
                    console.print(
                        f"[red]{label}: no provenance marker; pass --harness "
                        "with the format this copy is for.[/red]"
                    )
            failed += 1
            continue
        report = lint_skill(skill_dir, target)
        where = "" if one else f"{label}: "
        for issue in report.issues:
            path_one, line = checks.locate(skill_dir, issue.rule)
            findings.append(
                checks.finding(
                    level=issue.level,
                    rule=issue.rule,
                    skill=skill_dir.name,
                    target=target.value,
                    path=skill_dir,
                    file=path_one,
                    line=line,
                    message=issue.message,
                )
            )
            if as_json:
                continue
            color = "red" if issue.level == "error" else "yellow"
            console.print(
                f"[{color}]{escape(issue.level.upper())}[/] "
                f"{where}{escape(issue.rule)}: {escape(issue.message)}"
            )
        if report.ok:
            if not as_json:
                console.print(f"{OK} {label} is what {target.value} expects")
        else:
            failed += 1

    if not one and not as_json:
        console.print(
            f"\n[bold]{len(skill_dirs)} copy(ies) checked, {failed} failed[/bold]"
        )

    if as_json:
        click.echo(
            json.dumps(
                checks.document(
                    command="lint",
                    path=Path(path),
                    checked=len(skill_dirs),
                    failed=failed,
                    findings=findings,
                ),
                indent=2,
            )
        )

    if failed:
        raise SystemExit(1)


def _lint_target(path: Path, harness: str | None) -> AgentFormat | None:
    """The format to lint a copy against: --harness, or its marker.

    ``None`` means neither named one. One copy cannot guess it and stops, but
    a tree run names the copy and goes on, so one markerless folder does not
    hide the result for every other copy beside it.
    """
    if harness:
        return _parse_format(harness)
    recorded = read_marker(path).get("target-format")
    if recorded:
        try:
            return AgentFormat(str(recorded))
        except ValueError:
            pass
    return None


@main.command("convert")
@click.argument("source", type=click.Path(exists=True, path_type=Path))
@click.option(
    "--to",
    "targets",
    multiple=True,
    required=True,
    help="Target format(s): hermes, codex, cursor, claude-code, etc.",
)
@click.option(
    "-o",
    "--output",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Output directory (default: ./converted-skills/<format>/...)",
)
@click.option(
    "--no-validate", is_flag=True, help="Skip pre-conversion validation warnings"
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what each conversion would write, change nothing",
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace a hand-written skill or a copy edited by hand",
)
def convert_cmd(
    source: Path,
    targets: tuple[str, ...],
    output: Path | None,
    no_validate: bool,
    dry_run: bool,
    force: bool,
) -> None:
    """Convert one skill or a tree of skills to target agent format(s).

    `--dry-run` lists the files each conversion would write, and the folder
    it would write them in, without creating the output folder or a single
    file: the export runs in a temporary directory, so the list, the warnings
    and `--no-validate` are the ones a real run would produce. It also says
    when a copy is already where one would land, and warns when that copy is
    hand-written or was edited by hand, because a run replaces it.

    A run only replaces a copy skill-bridge wrote itself and nobody edited
    since: a hand-written skill, or one whose edits are somebody's work, stops
    the run with exit code 1 and is left exactly as it is. `--force` is the
    deliberate way to replace that copy anyway.

    A run over a tree checks every destination before writing any of them, so
    when one skill would be replaced none of them is converted: the run would
    otherwise leave the skills before it converted and the rest not.

    Two skills that share a name convert into one folder, where the second
    would replace the first: the run refuses that too, and `--force` does not
    change it, because the copy replaced is one the run just wrote.
    """
    load_exporters()
    formats = [_parse_format(t) for t in targets]

    if (source / "SKILL.md").is_file() or (source / "skill.md").is_file():
        skill_dirs = [source]
    else:
        skill_dirs = find_skills(source)
        if not skill_dirs:
            console.print(
                f"[red]No SKILL.md files found under {escape(str(source))}[/red]"
            )
            raise SystemExit(1)

    base_out = output or Path.cwd() / "converted-skills"
    placements = []
    for fmt in formats:
        exporter = get_exporter(fmt)
        fmt_out = base_out if len(formats) == 1 else base_out / fmt.value
        placements.append((fmt, fmt_out / exporter.default_output_subdir))

    # Two skills with one name convert into the same folder, where the second
    # would replace the first without a word; --force cannot pick one of them,
    # so the run refuses instead of losing one silently. A dry run refuses it
    # too: listing both would say the tree is fine when a run writes neither.
    try:
        clashes = [
            clash
            for _fmt, fmt_out in placements
            for clash in duplicate_destinations(skill_dirs, fmt_out)
        ]
    except (OSError, ValueError) as exc:
        # A skill that cannot be read stops the run before anything is written,
        # with the file named instead of a traceback.
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc
    if clashes:
        _print_refusals(DuplicateDestinationsError(clashes))
        raise SystemExit(1)

    if not dry_run and not force:
        # Every destination before any of them is written: refusing only when
        # the offending skill is reached would leave the ones before it
        # converted and every skill after it untouched.
        try:
            refusals = [
                existing
                for _fmt, fmt_out in placements
                for existing in preflight_existing(skill_dirs, fmt_out)
            ]
        except (OSError, ValueError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        if refusals:
            _print_refusals(ExistingCopiesError(refusals))
            raise SystemExit(1)

    total = 0
    files = 0
    failed = 0

    with trash_batch():
        for fmt, fmt_out in placements:
            for skill_dir in skill_dirs:
                try:
                    if dry_run:
                        plan = plan_skill(
                            skill_dir, fmt, fmt_out, validate=not no_validate
                        )
                        total += 1
                        files += _print_plan(plan, force=force)
                        continue
                    result = convert_skill(
                        skill_dir,
                        fmt,
                        fmt_out,
                        validate=not no_validate,
                        protect_existing=not force,
                    )
                except ExistingCopyError as exc:
                    console.print(f"[red]{escape(str(exc))}[/red]")
                    raise SystemExit(1) from exc
                except (OSError, ValueError) as exc:
                    # One unreadable skill is reported and the rest still convert.
                    console.print(
                        f"[red]Skipped {escape(skill_dir.name)}: "
                        f"{escape(str(exc))}[/red]"
                    )
                    failed += 1
                    continue
                total += 1
                console.print(
                    f"{OK} {escape(result.skill_name)} {ARROW} {fmt.value} "
                    f"({escape(str(result.output_dir))})"
                )
                if result.replaced is not None:
                    console.print(
                        f"    [yellow]replaced {escape(result.replaced)}[/yellow]"
                    )
                for w in result.warnings:
                    _print_warning(w)

    if failed:
        raise SystemExit(1)
    if dry_run:
        console.print(
            f"\n[bold]Would write {files} file(s) in {total} skill(s)[/bold] "
            f"{ARROW} {escape(str(base_out))}\n"
            "[dim]Dry run: nothing written. Re-run without --dry-run to write "
            "it.[/dim]"
        )
        return
    console.print(
        f"\n[bold]Converted {total} skill(s)[/bold] {ARROW} {escape(str(base_out))}"
    )


@main.command("reverse")
@click.option(
    "--from",
    "source_format",
    required=True,
    help="Source agent format (e.g. hermes, codex)",
)
@click.option(
    "--to",
    "target_format",
    required=True,
    help="Target agent format (e.g. claude-code)",
)
@click.option(
    "--from-path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override source skills directory",
)
@click.option(
    "--to-path",
    type=click.Path(path_type=Path),
    default=None,
    help="Override target skills directory",
)
@click.option("--scope", type=click.Choice(["global", "project"]), default="global")
@click.option(
    "--skill",
    "skill_name",
    default=None,
    help="Convert a single skill by directory name",
)
@click.option("--no-validate", is_flag=True)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what each conversion would write, change nothing",
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace a hand-written skill or a copy edited by hand",
)
def reverse_cmd(
    source_format: str,
    target_format: str,
    from_path: Path | None,
    to_path: Path | None,
    scope: str,
    skill_name: str | None,
    no_validate: bool,
    dry_run: bool,
    force: bool,
) -> None:
    """Reverse-convert skills between agent install directories.

    Examples:

      skill-bridge reverse --from hermes --to claude-code

      skill-bridge reverse --from codex --to cursor --scope project

    A hand-written skill, or a copy whose edits are somebody's work, is not
    replaced: the run stops with exit code 1 and leaves that copy exactly as
    it is. `--force` is the deliberate way to replace it anyway.

    `--dry-run` lists the files each conversion would write, and the folder it
    would write them in, without writing anything; a copy a run would refuse
    is named with the `--force` that would replace it.

    Two skills that share a name convert into one folder, where the second
    would replace the first: the run refuses that too, and `--force` does not
    change it.
    """
    src_fmt = _parse_format(source_format)
    tgt_fmt = _parse_format(target_format)

    src_root = resolve_skill_path(src_fmt, scope=scope, override=from_path)
    tgt_root = resolve_skill_path(tgt_fmt, scope=scope, override=to_path)

    console.print(f"[bold]Source[/bold] ({src_fmt.value}): {escape(str(src_root))}")
    console.print(f"[bold]Target[/bold] ({tgt_fmt.value}): {escape(str(tgt_root))}")

    one_skill: Path | None = None
    if skill_name:
        one_skill = src_root / skill_name
        if not (one_skill / "SKILL.md").is_file():
            console.print(f"[red]Skill not found: {escape(str(one_skill))}[/red]")
            raise SystemExit(1)

    if dry_run:
        try:
            plans = (
                [plan_skill(one_skill, tgt_fmt, tgt_root, validate=not no_validate)]
                if one_skill is not None
                else plan_reverse(
                    src_fmt,
                    tgt_fmt,
                    source_path=from_path,
                    target_path=to_path,
                    scope=scope,
                    validate=not no_validate,
                )
            )
        except DuplicateDestinationsError as exc:
            _print_refusals(exc)
            raise SystemExit(1) from exc
        except (OSError, ValueError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        _print_dry_run(plans, force=force)
        return

    try:
        if one_skill is not None:
            results = [
                convert_skill(
                    one_skill,
                    tgt_fmt,
                    tgt_root,
                    validate=not no_validate,
                    protect_existing=not force,
                )
            ]
        else:
            results = reverse_convert(
                src_fmt,
                tgt_fmt,
                source_path=from_path,
                target_path=to_path,
                scope=scope,
                validate=not no_validate,
                protect_existing=not force,
            )
    except (
        ExistingCopyError,
        ExistingCopiesError,
        DuplicateDestinationsError,
    ) as exc:
        _print_refusals(exc)
        raise SystemExit(1) from exc
    except (OSError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    _print_results(results)
    console.print(f"\n[bold]Reverse sync complete:[/bold] {len(results)} skill(s)")


@main.command("sync")
@click.option("--profile", default=None, help="Profile name from skill-bridge.yaml")
@click.option(
    "-c", "--config", type=click.Path(exists=True, path_type=Path), default=None
)
@click.option("--skill", "skill_name", default=None, help="Sync only one skill by name")
@click.option(
    "--prune",
    is_flag=True,
    help="Remove generated copies whose source was deleted or renamed",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what sync would write and prune, change nothing",
)
@click.option(
    "--prefer",
    default=None,
    help="With duplicate skill names: sync the copy from this harness",
)
@click.option(
    "--newest",
    is_flag=True,
    help="With duplicate skill names: sync the copy edited most recently",
)
@click.option(
    "--merge",
    is_flag=True,
    help=(
        "With duplicate skill names: three-way merge the copies edited in "
        "several harnesses"
    ),
)
@click.option(
    "--all-profiles",
    is_flag=True,
    help="Sync every profile in the config, in turn",
)
@click.option(
    "--offline",
    is_flag=True,
    help=(
        "Use the checkouts already in the cache; never fetch or clone "
        "(a missing one is an error)"
    ),
)
@click.option(
    "--refresh-failure",
    type=click.Choice(["warn", "fail"]),
    default=None,
    help=(
        "What a failed git refresh does: warn uses the last checkout, "
        "fail stops the run (default: the profile's on_refresh_failure)"
    ),
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding the profile or checkout lock",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Machine-readable output for CI",
)
@click.pass_context
def sync_cmd(
    ctx: click.Context,
    profile: str | None,
    config: Path | None,
    skill_name: str | None,
    prune: bool,
    dry_run: bool,
    offline: bool,
    refresh_failure: str | None,
    prefer: str | None,
    newest: bool,
    merge: bool,
    all_profiles: bool,
    lock_timeout: float,
    as_json: bool,
) -> None:
    """Sync skills using skill-bridge.yaml profile (sources -> all targets).

    `--json` writes one document to stdout instead of lines: each conversion,
    each refresh failure and, with `--prune`, the planned and removed copies.
    With `--all-profiles` the document holds one entry per profile under
    `profiles`. Errors go to stderr so stdout stays valid JSON.
    """
    if prefer and newest:
        raise click.UsageError("Use --prefer <harness> or --newest, not both")
    if merge and (prefer or newest):
        raise click.UsageError(
            "Use --merge, --prefer <harness> or --newest, not more than one"
        )
    if all_profiles:
        if profile:
            raise click.UsageError("Use --profile NAME or --all-profiles, not both")
        try:
            names = list(load_config(config).profiles)
        except (FileNotFoundError, ValueError) as exc:
            _sync_error(str(exc), as_json)
        if not names:
            _sync_error("No profiles in the config to sync", as_json)
        failed = False
        documents: list[dict[str, object]] = []
        failed_profiles: list[str] = []
        for name in names:
            try:
                document = _sync_one(
                    profile=name,
                    config=config,
                    skill_name=skill_name,
                    prune=prune,
                    dry_run=dry_run,
                    offline=offline,
                    refresh_failure=refresh_failure,
                    prefer=prefer,
                    newest=newest,
                    merge=merge,
                    lock_timeout=lock_timeout,
                    as_json=as_json,
                )
                documents.append(document)
            except SystemExit as exc:
                # One profile failing must not leave the rest unsynced, but it
                # still has to reach the exit code.
                failed = failed or bool(exc.code)
                if exc.code:
                    failed_profiles.append(name)
        if as_json:
            payload: dict[str, object] = {
                "report-version": 1,
                "profiles": documents,
            }
            if failed_profiles:
                payload["failed-profiles"] = failed_profiles
            click.echo(json.dumps(payload, indent=2))
        if failed:
            raise SystemExit(1)
        return

    document = _sync_one(
        profile=profile,
        config=config,
        skill_name=skill_name,
        prune=prune,
        dry_run=dry_run,
        offline=offline,
        refresh_failure=refresh_failure,
        prefer=prefer,
        newest=newest,
        merge=merge,
        lock_timeout=lock_timeout,
        as_json=as_json,
    )
    if as_json:
        click.echo(json.dumps(document, indent=2))


def _sync_error(message: str, as_json: bool) -> None:
    """Report a sync error on stderr when stdout is a JSON document."""
    if as_json:
        click.echo(message, err=True)
    else:
        console.print(f"[red]{escape(message)}[/red]")
    raise SystemExit(1)


def _sync_result_dict(result, *, dry_run: bool) -> dict[str, object]:
    """One conversion as `sync --json` reports it."""
    if result.skipped:
        action = "skipped"
    else:
        action = "would-write" if dry_run else "synced"
    return {
        "skill": result.skill_name,
        "target": result.target_format.value,
        "source": str(result.source),
        "output": None if result.skipped else str(result.output_dir),
        "action": action,
        "replaced": result.replaced,
        "trash": result.trash_id,
        "warnings": list(result.warnings),
    }


def _removal_dict(item) -> dict[str, object]:
    """One pruned (or would-be pruned) copy as `sync --json` reports it."""
    return {
        "skill": item.skill_name,
        "target": item.target_format.value,
        "path": str(item.skill_dir),
        "reason": item.reason,
        "trash": item.trash_id,
    }


def _sync_one(
    *,
    profile: str | None,
    config: Path | None,
    skill_name: str | None,
    prune: bool,
    dry_run: bool,
    offline: bool,
    refresh_failure: str | None,
    prefer: str | None,
    newest: bool,
    merge: bool,
    lock_timeout: float,
    as_json: bool,
) -> dict[str, object]:
    """Sync one profile, print its report unless --json, and return the document."""
    try:
        cfg = load_config(config)
        prof = cfg.get_profile(profile)
    except KeyError as exc:
        _sync_error(str(exc.args[0]) if exc.args else str(exc), as_json)
    except (FileNotFoundError, ValueError) as exc:
        # ValueError is the config itself: a key with a value it cannot use is
        # one line to fix, not a traceback through the loader.
        _sync_error(str(exc), as_json)

    if not as_json:
        if prof.auto_sources:
            source_label = "auto (every other detected harness)"
        else:
            locs = prof.sources or ([prof.source] if prof.source else [])
            source_label = ", ".join(loc.describe() for loc in locs)
        console.print(
            f"[bold]Profile:[/bold] {escape(prof.name)}  "
            f"[bold]sources:[/bold] {escape(source_label)}"
        )

    pick = None
    if prefer:
        pick = prefer_harness(_parse_format(prefer))
    elif newest:
        pick = newest_copy

    results = []
    # A refresh that fails keeps its checkout; collecting it here is what makes
    # that visible, instead of a warning from deeper down that CI never reads.
    failures: list[RefreshFailure] = []
    warning: str | None = None
    missing_skill: FileNotFoundError | None = None
    if dry_run and not as_json:
        console.print("[dim]Dry run: nothing is written to any harness.[/dim]")
    try:
        results = run_sync(
            profile_name=profile,
            config_path=config,
            skill_name=skill_name,
            on_refresh_failure=refresh_failure,
            failures=failures,
            allow_fetch=not offline,
            pick=pick,
            merge=merge,
            dry_run=dry_run,
            lock_wait=lock_timeout,
        )
    except DuplicateDestinationsError as exc:
        if as_json:
            _sync_error(str(exc), as_json)
        _print_refusals(exc)
        raise SystemExit(1) from exc
    except ValueError as exc:
        # A skill that cannot be read is a message, not a traceback. It is not
        # "nothing to import": pruning must not run on a run that failed.
        _sync_error(str(exc), as_json)
    except (FileNotFoundError, RemoteError) as exc:
        if not prune or isinstance(exc, RemoteError):
            _sync_error(str(exc), as_json)
        # Nothing left to import is exactly when pruning matters most.
        warning = str(exc)
        if skill_name is not None:
            # A name given with --skill that no source holds may be a typo, or
            # its whole source directory may be gone. Pruning decides below
            # whether the name matched a stale copy.
            missing_skill = exc
        if not as_json:
            console.print(f"{WARN} {escape(warning)}")
    if not as_json:
        _print_results(results, dry_run=dry_run)
        for failure in failures:
            console.print(f"{WARN} {escape(failure.describe())}")
        skipped = sum(1 for result in results if result.skipped)
        verb = "Would write" if dry_run else "Synced"
        summary = f"[bold]{verb} {len(results) - skipped} conversion(s)[/bold]"
        if skipped:
            summary += f" [dim]({skipped} skipped)[/dim]"
        console.print(f"\n{summary}")

    outcome = None
    if prune:
        try:
            outcome = run_prune(
                profile_name=profile,
                config_path=config,
                skill_name=skill_name,
                dry_run=dry_run,
                lock_wait=lock_timeout,
            )
        except KeyError as exc:
            _sync_error(str(exc.args[0]) if exc.args else str(exc), as_json)
        except FileNotFoundError as exc:
            _sync_error(str(exc), as_json)
        if (
            missing_skill is not None
            and outcome is not None
            and not outcome.plan.items
            and not outcome.removed
        ):
            # Nothing was imported and nothing was pruned: the name is wrong,
            # so a CI gate must not pass on it.
            _sync_error(str(missing_skill), as_json)
        if not as_json:
            _print_removals(
                outcome.plan,
                outcome.removed,
                dry_run=dry_run,
                action="prune",
                dry_run_action="would prune",
            )

    skipped = sum(1 for result in results if result.skipped)
    document: dict[str, object] = {
        "report-version": 1,
        "profile": prof.name,
        "dry-run": dry_run,
        "conversions": [
            _sync_result_dict(result, dry_run=dry_run) for result in results
        ],
        "refresh-failures": [
            {
                "source": failure.git.label,
                "error": str(failure.error),
                "checkout": str(failure.path),
                "detail": failure.describe(),
            }
            for failure in failures
        ],
        "prune": (
            {
                "dry-run": dry_run,
                "planned": [_removal_dict(item) for item in outcome.plan.items],
                "removed": [_removal_dict(item) for item in outcome.removed],
            }
            if outcome is not None
            else None
        ),
        "summary": {
            "conversions": len(results) - skipped,
            "skipped": skipped,
            "refresh-failures": len(failures),
            "pruned": len(outcome.removed) if outcome is not None else 0,
        },
    }
    if warning is not None:
        document["warnings"] = [warning]
    return document


@main.command("fetch")
@click.option("--profile", default=None, help="Profile name from skill-bridge.yaml")
@click.option(
    "-c", "--config", type=click.Path(exists=True, path_type=Path), default=None
)
@click.option(
    "--refresh",
    is_flag=True,
    help="Fetch each remote's current commit instead of reusing the checkout",
)
@click.option(
    "--offline",
    is_flag=True,
    help="Only report checkouts already in the cache; never fetch or clone",
)
@click.option(
    "--refresh-failure",
    type=click.Choice(["warn", "fail"]),
    default=None,
    help=(
        "What a failed refresh does: warn uses the last checkout, "
        "fail stops the run (default: the profile's on_refresh_failure)"
    ),
)
@click.option(
    "--lock-timeout",
    type=float,
    default=DEFAULT_LOCK_WAIT,
    show_default=True,
    help="Seconds to wait for another run holding a checkout lock",
)
def fetch_cmd(
    profile: str | None,
    config: Path | None,
    refresh: bool,
    offline: bool,
    refresh_failure: str | None,
    lock_timeout: float,
) -> None:
    """Check out the profile's git sources and print where they landed.

    `sync` does this itself; the command exists to make the checkout
    discoverable — which copy of a skill a run reads, and where to look when a
    ref stops resolving. `--offline` reports the checkouts the cache already
    holds and fails on a repository that is not there, without fetching.
    """
    if refresh and offline:
        raise click.UsageError("Use --refresh or --offline, not both")
    try:
        cfg = load_config(config)
        prof = cfg.get_profile(profile)
    except KeyError as exc:
        message = str(exc.args[0]) if exc.args else str(exc)
        console.print(f"[red]{escape(message)}[/red]")
        raise SystemExit(1) from exc
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    locs = prof.sources or ([prof.source] if prof.source else [])
    git_locs = [loc for loc in locs if loc.git is not None]
    if not git_locs:
        console.print(f"[dim]Profile '{escape(prof.name)}' has no git sources.[/dim]")
        return

    failures: list[RefreshFailure] = []
    for loc in git_locs:
        assert loc.git is not None
        policy = refresh_failure or loc.on_refresh_failure or prof.on_refresh_failure
        try:
            path = checkout(
                loc.git,
                refresh=refresh,
                on_failure=policy,
                failures=failures,
                allow_fetch=not offline,
                lock_wait=lock_timeout,
            )
        except RemoteError as exc:
            console.print(f"[red]{escape(loc.git.label)}[/red]")
            console.print(f"  {escape(str(exc))}")
            raise SystemExit(1) from exc
        console.print(f"{loc.format.value:<14} {escape(loc.git.label)}")
        console.print(f"  {ARROW} {escape(str(path))}")

    for failure in failures:
        console.print(f"{WARN} {escape(failure.describe())}")
    console.print(f"\n[bold]{len(git_locs)} git source(s) ready[/bold]")


@main.command("watch")
@click.option("--profile", default=None, help="Profile name from skill-bridge.yaml")
@click.option(
    "-c", "--config", type=click.Path(exists=True, path_type=Path), default=None
)
@click.option(
    "--debounce", default=1.0, type=float, help="Seconds to debounce file changes"
)
@click.option(
    "--merge",
    "merge",
    is_flag=True,
    help="Combine copies edited in more than one harness instead of picking one",
)
@click.option(
    "--offline",
    is_flag=True,
    help="Use the checkouts already in the cache; never clone or fetch",
)
@click.option(
    "--fetch-interval",
    type=float,
    default=None,
    metavar="SECONDS",
    help="Fetch git sources every SECONDS and sync on a new commit",
)
def watch_cmd(
    profile: str | None,
    config: Path | None,
    debounce: float,
    merge: bool,
    offline: bool,
    fetch_interval: float | None,
) -> None:
    """Watch source skills and re-sync to targets on change (Ctrl+C to stop).

    `watch` never fetches an existing git checkout, but it does clone one the
    cache does not have yet; that is said before the clone starts. `--offline`
    turns the clone off too: an existing checkout is read as it stands and a
    missing one is an error naming `skill-bridge fetch`. `--fetch-interval
    SECONDS` turns periodic fetching on: every SECONDS each git source is
    fetched, and a sync runs when it moves to a new commit.
    """
    if fetch_interval is not None:
        if offline:
            raise click.UsageError("Use --fetch-interval or --offline, not both")
        if fetch_interval <= 0:
            raise click.UsageError("--fetch-interval must be greater than 0")
    try:
        cfg = load_config(config)
        prof = cfg.get_profile(profile)
    except KeyError as exc:
        message = str(exc.args[0]) if exc.args else str(exc)
        console.print(f"[red]{escape(message)}[/red]")
        raise SystemExit(1) from exc
    except (FileNotFoundError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc

    for location in git_sources(prof):
        assert location.git is not None
        dest = checkout_dir(location.git).resolve()
        if (dest / ".git").is_dir():
            note = (
                f"(fetching every {fetch_interval:g}s)"
                if fetch_interval is not None
                else "(watch does not fetch)"
            )
            console.print(
                f"[dim]Using checkout[/dim] {escape(location.git.label)}: "
                f"{escape(str(dest))} [dim]{note}[/dim]"
            )
        elif not offline:
            console.print(
                f"[cyan]Cloning[/cyan] {escape(location.git.label)}: "
                f"{escape(str(dest))}"
            )

    try:
        roots = watch_roots(prof, allow_fetch=not offline)
    except RemoteError as exc:
        # A git source that cannot be checked out is not a watch with no roots:
        # nothing would ever appear there, so the reason has to be said now
        # rather than left to a traceback out of the checkout.
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc
    label = "auto-detected harnesses" if prof.auto_sources else "sources"
    if roots:
        console.print(f"[bold]Watching[/bold] {label}:")
        for root in roots:
            console.print(f"  {escape(str(root))}")
    else:
        console.print(
            f"[bold]Watching[/bold] {label}: "
            "[yellow]none found yet, waiting for one to appear[/yellow]"
        )
    console.print(
        f"[bold]Targets:[/bold] {', '.join(t.format.value for t in prof.targets)}"
    )
    if merge:
        console.print("[bold]Edits:[/bold] merged across harnesses")
    if fetch_interval is not None:
        console.print(f"[bold]Git fetch:[/bold] every {fetch_interval:g}s")
    console.print("Press Ctrl+C to stop.\n")

    def on_sync(reason, results):
        console.print(f"\n[cyan]Sync triggered[/cyan] ({escape(str(reason))})")
        _print_results(results, show_path=False)

    def on_error(exc):
        console.print(f"[red]Sync failed:[/red] {escape(str(exc))}")

    def on_fetch_error(exc):
        console.print(f"[red]Fetch failed:[/red] {escape(str(exc))}")

    def on_prune(removed):
        for item in removed:
            console.print(
                f"[red]Removed[/red] {escape(item.skill_name)} "
                f"({item.target_format.value}) "
                f"[dim]{escape(item.reason)}[/dim]"
            )

    try:
        watch_from_config(
            profile_name=profile,
            config_path=config,
            debounce_seconds=debounce,
            on_sync=on_sync,
            on_error=on_error,
            on_prune=on_prune,
            on_fetch_error=on_fetch_error,
            merge=merge,
            allow_fetch=not offline,
            fetch_interval=fetch_interval,
        )
    except (ImportError, RuntimeError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc


@main.group("cache")
def cache_group() -> None:
    """Inspect and prune cached conversions and git checkouts."""


@cache_group.command("list")
def cache_list_cmd() -> None:
    """List cached conversions and git checkouts, with their size."""
    root = cache_root()
    console.print(f"[bold]Cache:[/bold] {escape(str(root))}")
    rows = cached_conversions()
    if rows:
        table = Table()
        table.add_column("Target", style="cyan")
        table.add_column("Size", justify="right")
        table.add_column("State")
        table.add_column("Entry", style="dim")
        for row in rows:
            state = "current" if row.current else "stale"
            table.add_row(
                escape(row.target or "?"),
                _format_bytes(row.bytes),
                state,
                escape(row.key[:12]),
            )
        console.print(table)
        total = sum(row.bytes for row in rows)
        console.print(f"[bold]{len(rows)} conversion(s)[/bold], {_format_bytes(total)}")
    else:
        console.print("[dim]No cached conversions.[/dim]")
    checkouts = cached_checkouts()
    if checkouts:
        console.print(f"\n[bold]Git checkouts[/bold] ({len(checkouts)}):")
        for item in checkouts:
            label = item.origin or item.path.name
            console.print(
                f"  {escape(label)} -> {escape(str(item.path))} "
                f"[dim]({_format_bytes(item.bytes)})[/dim]"
            )
    else:
        console.print("\n[dim]No git checkouts.[/dim]")


@cache_group.command("prune")
@click.option(
    "--all",
    "all_entries",
    is_flag=True,
    help="Remove every cached conversion, including current ones",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="List what would be removed without deleting it",
)
def cache_prune_cmd(all_entries: bool, dry_run: bool) -> None:
    """Remove stale cached conversions; git checkouts are kept.

    A stale entry is one the running code cannot read back: its manifest is
    missing or damaged, or it was written by a different converter version.
    `--all` removes every conversion entry; the next doctor or diff converts
    again. Git checkouts are sources, not derived output, so they stay.
    """
    removed, freed = prune_cache(all_entries=all_entries, dry_run=dry_run)
    verb = "would remove" if dry_run else "removed"
    for row in removed:
        console.print(
            f"[red]{verb:<12}[/] {escape(row.target or '?')} "
            f"[dim]{escape(row.key[:12])} ({_format_bytes(row.bytes)})[/dim]"
        )
    kept = len(cached_checkouts())
    if not removed:
        console.print("[dim]Nothing to prune.[/dim]")
    elif dry_run:
        console.print(
            f"\n[bold]Would remove {len(removed)} conversion(s), "
            f"freeing {_format_bytes(freed)}[/bold]. "
            "Re-run without --dry-run to delete them."
        )
    else:
        console.print(
            f"\n[bold]Removed {len(removed)} conversion(s), "
            f"freed {_format_bytes(freed)}[/bold]"
        )
    if kept:
        console.print(
            f"[dim]Kept {kept} git checkout(s): they are sources, "
            "not cache entries.[/dim]"
        )


@main.command("batch")
@click.argument(
    "source_root", type=click.Path(exists=True, file_okay=False, path_type=Path)
)
@click.option(
    "--all-agents", is_flag=True, help="Convert to every supported agent format"
)
@click.option(
    "--to",
    "targets",
    multiple=True,
    help="Target format(s) when not using --all-agents",
)
@click.option(
    "-o", "--output", type=click.Path(file_okay=False, path_type=Path), default=None
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Report what each conversion would write, change nothing",
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace hand-written skills or copies edited by hand",
)
def batch_cmd(
    source_root: Path,
    all_agents: bool,
    targets: tuple[str, ...],
    output: Path | None,
    dry_run: bool,
    force: bool,
) -> None:
    """Batch-convert every skill under a directory tree.

    A hand-written skill, or a copy whose edits are somebody's work, is not
    replaced: the run stops with exit code 1 and leaves that skill exactly as
    it is. `--force` is the deliberate way to replace it anyway.

    `--dry-run` lists what each conversion would write, and the folder it would
    write it in, without writing anything; a copy a run would refuse is named
    with the `--force` that would replace it.

    Two skills that share a name convert into one folder, where the second
    would replace the first: the run refuses that too, and `--force` does not
    change it.
    """
    load_exporters()
    if all_agents:
        formats = [e.format_id for e in all_exporters()]
    elif targets:
        formats = [_parse_format(t) for t in targets]
    else:
        console.print("[red]Specify --all-agents or one or more --to formats[/red]")
        raise SystemExit(1)

    if dry_run:
        try:
            plans = plan_batch(source_root, formats, output)
        except DuplicateDestinationsError as exc:
            _print_refusals(exc)
            raise SystemExit(1) from exc
        except (OSError, ValueError) as exc:
            console.print(f"[red]{escape(str(exc))}[/red]")
            raise SystemExit(1) from exc
        _print_dry_run(plans, force=force)
        return

    try:
        results = convert_batch(
            source_root, formats, output, protect_existing=not force
        )
    except (
        ExistingCopyError,
        ExistingCopiesError,
        DuplicateDestinationsError,
    ) as exc:
        _print_refusals(exc)
        raise SystemExit(1) from exc
    except (OSError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc
    _print_results(results)
    console.print(f"\n[bold]Done:[/bold] {len(results)} conversions")


@main.command("paths")
@click.argument("format_name")
@click.option(
    "--scope", type=click.Choice(["global", "project", "both"]), default="global"
)
def paths_cmd(format_name: str, scope: str) -> None:
    """Print the default install path for an agent format."""
    fmt = _parse_format(format_name)
    load_exporters()
    # A path is one value a script reads back, so the console must not wrap it
    # at its width the way it wraps prose.
    if scope == "both":
        for name in ("global", "project"):
            console.print(
                f"{name}: {escape(str(resolve_skill_path(fmt, scope=name)))}",
                soft_wrap=True,
            )
        return
    console.print(escape(str(resolve_skill_path(fmt, scope=scope))), soft_wrap=True)


if __name__ == "__main__":
    main()
