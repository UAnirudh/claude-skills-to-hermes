"""Connect a git skills repository to a profile in one command.

`skill-bridge add <url>` discovers the skills in a repository, chooses the
folder a profile should read, infers the source format when it can, and builds
the profile that `sync` and `watch` use. The CLI writes or updates the config
and runs the first sync; this module holds the reusable pieces.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from skill_bridge.agent_paths import resolve_skill_path
from skill_bridge.config import BridgeConfig, SkillLocation, SyncProfile
from skill_bridge.models import AgentFormat
from skill_bridge.parser import find_skills, load_skill
from skill_bridge.remote import GitSource


class AddError(ValueError):
    """A repository cannot be added: no skills, or a profile already has its name."""


@dataclass(frozen=True)
class RepositoryLayout:
    """What a checkout holds and what its profile needs to read it."""

    skills: list[Path]
    names: list[str]
    source_format: AgentFormat
    subdir: str | None


def _common_subdir(root: Path, skills: list[Path]) -> str | None:
    """The shared folder holding ``skills`` relative to the checkout ``root``.

    ``skills`` itself for a repository of skills, or None when the skills sit
    at the top level (or the repository root is the skill). Keeping the shared
    folder means a skill added there later is picked up without editing the
    profile.
    """
    parents = [skill.parent for skill in skills if skill.parent.is_relative_to(root)]
    if not parents:
        # The repository root itself is a skill, so its parent is outside the
        # checkout; the root is the folder the profile reads.
        return None
    common = Path(os.path.commonpath([str(parent) for parent in parents]))
    if common == root:
        return None
    return common.relative_to(root).as_posix()


def discover_repository(root: Path, *, label: str | None = None) -> RepositoryLayout:
    """Find the skills under a checked-out repository and what reads them.

    The source format is the one harness every readable skill points at, when
    they agree; standalone skills with no harness hints, or a repository that
    mixes harnesses, use the open standard (``openagents``). A skill whose
    ``SKILL.md`` cannot be read is still counted by folder name: adding the
    repository must not fail because one skill is broken.
    """
    root = root.resolve()
    skills = find_skills(root)
    if not skills:
        where = label or str(root)
        raise AddError(
            f"No SKILL.md found in {where}. Check the repository, or pass "
            "--path <folder> to read a different folder."
        )
    names: list[str] = []
    formats: set[AgentFormat] = set()
    for skill in skills:
        try:
            bundle = load_skill(skill)
        except (OSError, ValueError):
            names.append(skill.name)
            continue
        names.append(bundle.name)
        if bundle.source_format and bundle.source_format is not AgentFormat.GENERIC:
            formats.add(bundle.source_format)
    source_format = next(iter(formats)) if len(formats) == 1 else AgentFormat.OPENAGENTS
    return RepositoryLayout(
        skills=skills,
        names=names,
        source_format=source_format,
        subdir=_common_subdir(root, skills),
    )


def source_with_subdir(git: GitSource, subdir: str | None) -> GitSource:
    """``git`` pointed at ``subdir`` when a repository's layout needs one."""
    if subdir is None or git.subdir == subdir:
        return git
    return replace(git, subdir=subdir)


def target_locations(
    formats: list[AgentFormat],
    *,
    scope: str = "global",
    project: Path | None = None,
    target_path: Path | None = None,
) -> list[SkillLocation]:
    """Target skill directories for ``formats``, one per real directory.

    Shared directories (Codex and Amp both read ``.agents/skills``) appear
    once, as `install` writes them, so one skill is not converted twice.
    """
    scopes = ["global", "project"] if scope == "both" else [scope]
    targets: list[SkillLocation] = []
    seen: set[str] = set()
    for fmt in formats:
        for one_scope in scopes:
            path = resolve_skill_path(
                fmt, scope=one_scope, project=project, override=target_path
            )
            key = os.path.realpath(path)
            if key in seen:
                continue
            seen.add(key)
            targets.append(
                SkillLocation(
                    format=fmt,
                    path=path,
                    scope="custom" if target_path else one_scope,
                )
            )
    return targets


def profile_for_repository(
    name: str,
    git: GitSource,
    source_format: AgentFormat,
    targets: list[SkillLocation],
) -> SyncProfile:
    """The profile that reads ``git`` and writes the skills into ``targets``."""
    return SyncProfile(
        name=name,
        source=None,
        sources=[
            SkillLocation(
                format=source_format,
                path=Path("."),
                scope="remote",
                git=git,
            )
        ],
        targets=targets,
        watch=True,
        validate=True,
    )


def add_profile(
    config: BridgeConfig,
    profile: SyncProfile,
    *,
    force: bool = False,
) -> BridgeConfig:
    """Put ``profile`` in ``config``, refusing to replace an existing one.

    Other profiles stay as they are. A config that gains its first profile (or
    whose default no longer exists) points its default at the new profile.
    """
    if profile.name in config.profiles and not force:
        raise AddError(
            f"Profile '{profile.name}' already exists. Use --profile NAME to "
            "add another profile, or --force to replace it."
        )
    config.profiles[profile.name] = profile
    if config.default_profile not in config.profiles:
        config.default_profile = profile.name
    return config
