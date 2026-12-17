"""Profile-based configuration for skill-bridge."""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from skill_bridge.agent_paths import global_skill_root, resolve_skill_path
from skill_bridge.models import AgentFormat
from skill_bridge.remote import GitSource, normalize_refresh_policy
from skill_bridge.utils import atomic_write_text

DEFAULT_CONFIG_NAME = "skill-bridge.yaml"
AUTO_SOURCE_TOKENS = {"auto", "all", "*"}


@dataclass
class SkillLocation:
    format: AgentFormat
    path: Path
    scope: str = "global"  # global | project | custom | remote
    #: Set on a source that lives in git. `path` is a placeholder until the
    #: checkout happens: `sync.profile_sources` fills in where it landed.
    git: GitSource | None = None
    #: What a failed refresh of this source does: ``warn`` or ``fail``. None
    #: follows the profile's setting, so only the source that needs stricter
    #: rules than the rest can set it.
    on_refresh_failure: str | None = None

    @classmethod
    def from_dict(
        cls, data: dict[str, Any] | str, project: Path | None = None
    ) -> SkillLocation:
        if isinstance(data, str):
            data = {"format": data}
        fmt = AgentFormat.from_string(str(data["format"]))
        raw_policy = data.get("on_refresh_failure")
        if data.get("git"):
            # A git source is read through its checkout in the cache, so there
            # is no directory to resolve here: cloning while parsing would make
            # every config read — `detect`, `doctor --schema`, a watch start —
            # depend on the network.
            return cls(
                format=fmt,
                path=Path("."),
                scope="remote",
                git=GitSource.parse(
                    data["git"],
                    ref=data.get("ref"),
                    subdir=data.get("path") or data.get("subdir"),
                    token_env=data.get("token_env"),
                    token_user=data.get("token_user"),
                ),
                on_refresh_failure=(
                    normalize_refresh_policy(raw_policy)
                    if raw_policy is not None
                    else None
                ),
            )
        if raw_policy is not None:
            raise ValueError(
                "on_refresh_failure applies to a git source, not a local directory"
            )
        scope = str(data.get("scope", "custom" if data.get("path") else "global"))
        path_raw = data.get("path")
        path = resolve_skill_path(fmt, scope=scope, project=project, override=path_raw)
        return cls(format=fmt, path=path, scope=scope)

    def describe(self) -> str:
        """How this location is named in messages and profile headers."""
        return (
            f"{self.format.value}:{self.git.label}"
            if self.git
            else f"{self.format.value}:{self.path}"
        )


@dataclass
class SyncProfile:
    name: str
    source: SkillLocation | None = None
    targets: list[SkillLocation] = field(default_factory=list)
    sources: list[SkillLocation] = field(default_factory=list)
    auto_sources: bool = False
    #: Scope used to resolve ``sources: auto`` (``global`` or ``project``).
    source_scope: str = "global"
    watch: bool = True
    validate: bool = True
    #: What a failed git refresh does here: ``warn`` uses the last checkout,
    #: ``fail`` stops the run. A profile that feeds CI should set ``fail`` so a
    #: checkout the run could not update is never converted behind its back.
    on_refresh_failure: str = "warn"

    @classmethod
    def from_dict(
        cls, name: str, data: dict[str, Any], project: Path | None = None
    ) -> SyncProfile:
        raw_sources = data.get("sources")
        sources: list[SkillLocation] = []
        auto_sources = False
        if isinstance(raw_sources, str):
            if raw_sources.strip().lower() in AUTO_SOURCE_TOKENS:
                auto_sources = True
            else:
                sources = [SkillLocation.from_dict(raw_sources, project=project)]
        elif isinstance(raw_sources, list):
            sources = [
                SkillLocation.from_dict(item, project=project) for item in raw_sources
            ]

        source = (
            SkillLocation.from_dict(data["source"], project=project)
            if data.get("source")
            else None
        )
        if source is None and not sources and not auto_sources:
            raise ValueError(
                f"Profile '{name}' needs 'source' or 'sources' "
                "(use 'sources: auto' to import from every other harness)"
            )

        return cls(
            name=name,
            source=source,
            targets=_targets(name, data.get("targets", []), project),
            sources=sources,
            auto_sources=auto_sources,
            source_scope=str(data.get("scope", "global")),
            watch=bool(data.get("watch", True)),
            validate=bool(data.get("validate", True)),
            on_refresh_failure=normalize_refresh_policy(data.get("on_refresh_failure")),
        )


@dataclass
class BridgeConfig:
    profiles: dict[str, SyncProfile] = field(default_factory=dict)
    default_profile: str = "default"
    config_path: Path | None = None

    def get_profile(self, name: str | None = None) -> SyncProfile:
        key = name or self.default_profile
        if key not in self.profiles:
            valid = ", ".join(self.profiles) or "(none)"
            raise KeyError(f"Profile '{key}' not found. Available: {valid}")
        return self.profiles[key]


def default_config(project: Path | None = None) -> BridgeConfig:
    """Sensible starter profile: Claude Code -> Hermes + Codex + Cursor."""
    project = project or Path.cwd()
    source = SkillLocation(
        format=AgentFormat.CLAUDE_CODE,
        path=global_skill_root(AgentFormat.CLAUDE_CODE),
        scope="global",
    )
    targets = [
        SkillLocation(
            format=AgentFormat.HERMES,
            path=global_skill_root(AgentFormat.HERMES),
            scope="global",
        ),
        SkillLocation(
            format=AgentFormat.CODEX,
            path=global_skill_root(AgentFormat.CODEX),
            scope="global",
        ),
        SkillLocation(
            format=AgentFormat.CURSOR,
            path=global_skill_root(AgentFormat.CURSOR),
            scope="global",
        ),
    ]
    profile = SyncProfile(name="default", source=source, targets=targets)
    return BridgeConfig(profiles={"default": profile}, default_profile="default")


def _dedupe_locations(locations: Iterable[SkillLocation]) -> list[SkillLocation]:
    """Keep the first location for each real skill directory."""
    unique: list[SkillLocation] = []
    seen: set[str] = set()
    for loc in locations:
        # A git source has no directory until it is checked out, so its
        # identity is the repository and ref rather than a placeholder path.
        key = (
            f"git:{loc.git.url}#{loc.git.ref}"
            if loc.git
            else os.path.realpath(loc.path)
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(loc)
    return unique


def _targets(
    profile: str, raw: Iterable[dict[str, Any] | str], project: Path | None
) -> list[SkillLocation]:
    """Parse a profile's targets, which have to be directories we can write."""
    targets: list[SkillLocation] = []
    for item in raw:
        loc = SkillLocation.from_dict(item, project=project)
        if loc.git is not None:
            raise ValueError(
                f"Profile '{profile}': a target must be a local directory; "
                "'git:' is only for sources"
            )
        targets.append(loc)
    return targets


def auto_import_config(
    target: AgentFormat | Iterable[AgentFormat],
    *,
    from_formats: list[AgentFormat] | None = None,
    scope: str = "global",
    project: Path | None = None,
    target_path: Path | None = None,
) -> BridgeConfig:
    """Profile that pulls skills from every other harness into ``target``.

    ``target`` may be one harness or several (``install --all``); several gives
    one profile with several targets, so a single ``sync`` refreshes them all.
    ``scope`` keeps the written profile pointed at the directory the import
    actually wrote to: ``install --scope project`` targets the project root, so
    ``sync`` and ``watch`` refresh that copy instead of a separate global one.
    ``scope="both"`` covers the global and project copies of each target.
    """
    if isinstance(target, AgentFormat):
        wanted = [target]
    else:
        wanted = list(target)

    target_formats: list[AgentFormat] = []
    for fmt in wanted:
        if fmt is not AgentFormat.GENERIC and fmt not in target_formats:
            target_formats.append(fmt)
    if not target_formats:
        raise ValueError("auto_import_config needs at least one target harness")
    if target_path and len(target_formats) > 1:
        raise ValueError("target_path only makes sense for a single target harness")

    resolved_scope = "project" if scope == "project" else "global"
    # ``both`` writes and refreshes both copies; every other scope is one copy.
    scopes = ["global", "project"] if scope == "both" else [resolved_scope]
    # Harnesses can share a directory (Codex and Amp both use .agents/skills);
    # writing one target per format would convert every skill twice.
    targets = _dedupe_locations(
        SkillLocation(
            format=fmt,
            path=resolve_skill_path(
                fmt, scope=one_scope, project=project, override=target_path
            ),
            scope="custom" if target_path else one_scope,
        )
        for fmt in target_formats
        for one_scope in scopes
    )
    sources: list[SkillLocation] = []
    for fmt in from_formats or []:
        if fmt in target_formats:
            continue
        for one_scope in scopes:
            sources.append(
                SkillLocation(
                    format=fmt,
                    path=resolve_skill_path(fmt, scope=one_scope, project=project),
                    scope=one_scope,
                )
            )

    profile = SyncProfile(
        name="auto-import",
        source=None,
        targets=targets,
        sources=sources,
        auto_sources=not sources,
        source_scope="both" if scope == "both" else resolved_scope,
        watch=True,
        validate=True,
    )
    return BridgeConfig(
        profiles={"auto-import": profile}, default_profile="auto-import"
    )


def update_auto_import_config(
    existing: BridgeConfig,
    target: AgentFormat | Iterable[AgentFormat],
    *,
    from_formats: list[AgentFormat] | None = None,
    scope: str = "global",
    project: Path | None = None,
    target_path: Path | None = None,
    replace_targets: bool = False,
) -> BridgeConfig:
    """Refresh the ``auto-import`` profile in ``existing`` for ``target``.

    Targets already in the profile are kept, so a harness whose directory is
    missing right now is not dropped, and newly detected harnesses are added.
    ``replace_targets`` writes exactly ``target`` instead: an explicit
    ``install --harness hermes --scope project`` must move the profile to the
    project directory rather than keep refreshing the global one.
    An explicit ``sources:`` list the user edited and every other profile are
    preserved; passing ``from_formats`` replaces the sources as usual.
    """
    cfg = auto_import_config(
        target,
        from_formats=from_formats,
        scope=scope,
        project=project,
        target_path=target_path,
    )
    profile = cfg.profiles["auto-import"]
    old = existing.profiles.get("auto-import")
    if old is not None:
        if not replace_targets:
            profile.targets = _dedupe_locations([*old.targets, *profile.targets])
        if not profile.sources and old.sources:
            profile.sources = list(old.sources)
            profile.auto_sources = False
        # What a failed refresh does is a choice about this profile, not a
        # default `install` has an opinion on: re-running it must not turn a
        # CI profile that said `fail` back into one that only warns.
        profile.on_refresh_failure = old.on_refresh_failure
    for name, other in existing.profiles.items():
        if name != "auto-import":
            cfg.profiles[name] = other
    if existing.default_profile in cfg.profiles:
        cfg.default_profile = existing.default_profile
    return cfg


def _portable_path(path: Path, base: Path | None) -> str:
    """``path`` relative to the config's directory when it sits underneath it.

    A committed config has to mean the same thing in a fresh clone, and an
    absolute path does not: it names the checkout that generated the file.
    A path outside the config's directory stays absolute: writing it as
    ``../../home/...`` made a config copied to another depth point somewhere
    else, which is not what a home directory or custom target means.
    """
    if base is not None:
        try:
            relative = Path(os.path.relpath(path, base))
        except ValueError:  # different drives on Windows
            pass
        else:
            if not relative.parts or relative.parts[0] != "..":
                return relative.as_posix()
    return str(path)


def config_to_dict(config: BridgeConfig, *, base: Path | None = None) -> dict[str, Any]:
    def loc_dict(loc: SkillLocation) -> dict[str, Any]:
        d: dict[str, Any] = {"format": loc.format.value}
        if loc.git is not None:
            # The URL as the profile wrote it: credentials belong in the file
            # the user controls, not in the source's name or its messages.
            d["git"] = loc.git.config_url
            if loc.git.ref:
                d["ref"] = loc.git.ref
            if loc.git.subdir:
                d["path"] = loc.git.subdir
            # A variable's name, never its value: the secret stays in the
            # environment the run was started with.
            if loc.git.token_env:
                d["token_env"] = loc.git.token_env
            if loc.git.token_user:
                d["token_user"] = loc.git.token_user
            if loc.on_refresh_failure:
                d["on_refresh_failure"] = loc.on_refresh_failure
            return d
        if loc.scope != "global":
            d["scope"] = loc.scope
        # Always write explicit path for clarity in user configs
        d["path"] = _portable_path(loc.path, base)
        return d

    profiles: dict[str, Any] = {}
    for name, profile in config.profiles.items():
        entry: dict[str, Any] = {}
        if profile.auto_sources:
            entry["sources"] = "auto"
        elif profile.sources:
            entry["sources"] = [loc_dict(s) for s in profile.sources]
        if profile.source is not None:
            entry["source"] = loc_dict(profile.source)
        entry["targets"] = [loc_dict(t) for t in profile.targets]
        if profile.source_scope != "global":
            entry["scope"] = profile.source_scope
        entry["watch"] = profile.watch
        entry["validate"] = profile.validate
        if profile.on_refresh_failure != "warn":
            # Written only when it is not the default: a config that never
            # mentions it reads as an offline-friendly one.
            entry["on_refresh_failure"] = profile.on_refresh_failure
        profiles[name] = entry

    return {
        "default_profile": config.default_profile,
        "profiles": profiles,
    }


def _target_identity(item: Any, base: Path | None) -> str:
    """Stable name for one raw target entry, so a merge can spot a duplicate."""
    try:
        loc = SkillLocation.from_dict(item, project=base)
    except (KeyError, TypeError, ValueError):
        return repr(item)
    if loc.git is not None:
        return f"git:{loc.git.url}#{loc.git.ref}"
    return f"{loc.format.value}:{os.path.realpath(loc.path)}"


def _require_mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} is not a mapping")
    return value


def merge_config_snapshot_text(
    current_text: str, snapshot_text: str, *, base: Path | None = None
) -> str | None:
    """Add missing profiles and targets from a saved config to an existing one.

    Restoring a snapshot must not throw away edits made since it was saved, so
    an existing config only gains the profiles and targets that are missing.
    The saved default profile comes back when the profile it names was added.
    Returns None when nothing is missing. Raises ValueError for bad YAML and
    TypeError for an invalid config shape, so the caller stops the restore
    instead of treating an unreadable config as if it needed no change.
    """
    try:
        current = yaml.safe_load(current_text)
        saved = yaml.safe_load(snapshot_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid config YAML: {exc}") from exc
    if current is None:
        current = {}
    current = _require_mapping(current, "current config")
    saved = _require_mapping(saved, "saved config snapshot")
    saved_profiles = _require_mapping(
        saved.get("profiles"), "saved config snapshot profiles"
    )
    current_profiles = current.get("profiles")
    if current_profiles is None:
        current_profiles = {}
        current["profiles"] = current_profiles
    current_profiles = _require_mapping(current_profiles, "current config profiles")

    changed = False
    added_profiles: set[str] = set()
    for name, raw_saved_profile in saved_profiles.items():
        saved_profile = _require_mapping(raw_saved_profile, f"saved profile {name!r}")
        if name not in current_profiles:
            current_profiles[name] = saved_profile
            added_profiles.add(name)
            changed = True
            continue
        existing = _require_mapping(current_profiles[name], f"current profile {name!r}")
        saved_targets = saved_profile.get("targets")
        if saved_targets is None:
            continue
        if not isinstance(saved_targets, list):
            raise TypeError(f"saved profile {name!r} targets is not a list")
        targets = existing.get("targets")
        if targets is None:
            targets = []
            existing["targets"] = targets
        if not isinstance(targets, list):
            raise TypeError(f"current profile {name!r} targets is not a list")
        known = {_target_identity(target, base) for target in targets}
        for target in saved_targets:
            key = _target_identity(target, base)
            if key not in known:
                targets.append(target)
                known.add(key)
                changed = True

    saved_default = saved.get("default_profile")
    if (
        isinstance(saved_default, str)
        and saved_default in current_profiles
        and (saved_default in added_profiles or "default_profile" not in current)
        and current.get("default_profile") != saved_default
    ):
        current["default_profile"] = saved_default
        changed = True
    if not changed:
        return None
    return yaml.safe_dump(current, sort_keys=False, allow_unicode=True)


def save_config(config: BridgeConfig, path: Path | None = None) -> Path:
    path = path or Path.cwd() / DEFAULT_CONFIG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        yaml.safe_dump(
            config_to_dict(config, base=path.parent),
            sort_keys=False,
            allow_unicode=True,
        ),
    )
    config.config_path = path
    return path


def _config_candidates(project: Path) -> list[Path]:
    """Every place ``load_config`` looks for a config, in priority order."""
    return [
        project / DEFAULT_CONFIG_NAME,
        project / ".skill-bridge" / DEFAULT_CONFIG_NAME,
        Path.home() / DEFAULT_CONFIG_NAME,
    ]


def load_config(path: Path | None = None, project: Path | None = None) -> BridgeConfig:
    project = project or Path.cwd()
    candidates = [path] if path else _config_candidates(project)
    for candidate in candidates:
        if candidate and candidate.is_file():
            data = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                raise ValueError(f"Invalid config file: {candidate}")
            profiles_raw = data.get("profiles") or {}
            # Relative paths in the file mean relative to the file: that is what
            # makes a committed config survive a clone at another path.
            base = candidate.parent
            profiles = {
                name: SyncProfile.from_dict(name, pdata, project=base)
                for name, pdata in profiles_raw.items()
            }
            cfg = BridgeConfig(
                profiles=profiles,
                default_profile=str(data.get("default_profile", "default")),
                config_path=candidate,
            )
            return cfg
    raise FileNotFoundError(f"No {DEFAULT_CONFIG_NAME} found. Run: skill-bridge init")


@dataclass
class ForgottenTargets:
    """Config files changed by forgetting the targets ``uninstall`` emptied."""

    updated: list[Path] = field(default_factory=list)
    deleted: list[Path] = field(default_factory=list)


def _config_files(config: Path | None, project: Path) -> list[Path]:
    """Existing config files to consider, each path once."""
    candidates = [config] if config else _config_candidates(project)
    seen: set[str] = set()
    files: list[Path] = []
    for path in candidates:
        key = os.path.realpath(path)
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        files.append(path)
    return files


def _configs_targeting(
    locations: Iterable[SkillLocation],
    *,
    config: Path | None = None,
    project: Path | None = None,
) -> list[tuple[Path, str]]:
    """Existing config files targeting ``locations``, with their current text."""
    project = project or Path.cwd()
    gone = {os.path.realpath(loc.path) for loc in locations}
    if not gone:
        return []
    found: list[tuple[Path, str]] = []
    for path in _config_files(config, project):
        try:
            loaded = load_config(path, project=project)
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError, yaml.YAMLError):
            continue
        if any(
            os.path.realpath(target.path) in gone
            for profile in loaded.profiles.values()
            for target in profile.targets
        ):
            found.append((path, text))
    return found


def config_files_for_targets(
    locations: Iterable[SkillLocation],
    *,
    config: Path | None = None,
    project: Path | None = None,
) -> list[Path]:
    """Existing config files with a profile target in one of ``locations``."""
    return [
        path
        for path, _text in _configs_targeting(locations, config=config, project=project)
    ]


def config_snapshots_for(
    locations: Iterable[SkillLocation],
    *,
    config: Path | None = None,
    project: Path | None = None,
) -> list[tuple[Path, str]]:
    """Read the config files whose targets an uninstall is about to change.

    The text is captured before ``forget_targets`` edits or deletes the file,
    so a trash entry can put the profile back when its copy is restored.
    """
    return _configs_targeting(locations, config=config, project=project)


def forget_targets(
    locations: Iterable[SkillLocation],
    *,
    config: Path | None = None,
    project: Path | None = None,
) -> ForgottenTargets:
    """Drop profile targets that point at skill folders being uninstalled.

    Deleting the copies is only half of an uninstall: the profile that
    produced them stays in the config, so the next ``sync`` (or a running
    ``watch``) puts every one of them back. This removes exactly the targets
    that name one of ``locations``.

    Matching is by real path, so uninstalling one directory never disturbs a
    profile aimed at another, and a user's own profiles are only touched when
    they point at the removed directory too. A profile left without any target
    is dropped; a config file left without any profile is deleted.

    ``config`` names one file explicitly, for a profile kept outside the
    directories ``load_config`` searches; only that file is considered then.
    """
    project = project or Path.cwd()
    gone = {os.path.realpath(loc.path) for loc in locations}
    result = ForgottenTargets()
    if not gone:
        return result

    for path in _config_files(config, project):
        try:
            loaded = load_config(path, project=project)
        except (OSError, ValueError, yaml.YAMLError):
            continue  # a config we cannot read is not ours to rewrite

        changed = False
        for name in list(loaded.profiles):
            profile = loaded.profiles[name]
            kept = [
                target
                for target in profile.targets
                if os.path.realpath(target.path) not in gone
            ]
            if len(kept) == len(profile.targets):
                continue
            changed = True
            profile.targets = kept
            if not kept:
                del loaded.profiles[name]
        if not changed:
            continue

        if loaded.profiles:
            if loaded.default_profile not in loaded.profiles:
                loaded.default_profile = next(iter(loaded.profiles))
            save_config(loaded, path)
            result.updated.append(path)
            continue

        path.unlink()
        result.deleted.append(path)
        # Do not leave an empty .skill-bridge/ behind after its only file goes.
        if path.parent.name == ".skill-bridge" and not any(path.parent.iterdir()):
            path.parent.rmdir()
    return result


def init_config_interactive(
    *,
    source_format: AgentFormat | None = None,
    target_formats: list[AgentFormat] | None = None,
    project: Path | None = None,
) -> BridgeConfig:
    project = project or Path.cwd()
    src_fmt = source_format or AgentFormat.CLAUDE_CODE
    tgt_fmts = target_formats or [
        AgentFormat.HERMES,
        AgentFormat.CODEX,
        AgentFormat.CURSOR,
    ]

    source = SkillLocation(
        format=src_fmt, path=global_skill_root(src_fmt), scope="global"
    )
    targets = [
        SkillLocation(format=f, path=global_skill_root(f), scope="global")
        for f in tgt_fmts
    ]
    profile = SyncProfile(name="default", source=source, targets=targets)
    return BridgeConfig(profiles={"default": profile}, default_profile="default")
