"""Shared utilities for skill conversion."""

from __future__ import annotations

import os
import re
import shutil
import uuid
from pathlib import Path
from typing import Any

import yaml

from skill_bridge.models import SkillBundle

#: Prefix of a temporary folder a conversion or restore stages in.
STAGING_PREFIX = ".skill-bridge-tmp-"


def _fsync_dir(directory: Path) -> None:
    """Flush a directory entry after a rename, where the platform allows it."""
    try:
        handle = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        os.close(handle)


def atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text through a temporary file and rename it into place."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def slugify_name(raw: str) -> str:
    slug = raw.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug[:64] or "unnamed-skill"


def ordered_mapping(data: dict[str, Any]) -> dict[str, Any]:
    """Deterministic key order: name, description, then the rest sorted.

    Conversions can reach the same frontmatter through different hops, so the
    insertion order of ``metadata`` differs. Sorting here is what keeps
    repeated conversions byte-identical.
    """
    ordered: dict[str, Any] = {}
    for key in ("name", "description"):
        if key in data:
            ordered[key] = data[key]
    for key in sorted(k for k in data if k not in ordered):
        value = data[key]
        ordered[key] = ordered_mapping(value) if isinstance(value, dict) else value
    return ordered


def dump_frontmatter(data: dict[str, Any]) -> str:
    return yaml.safe_dump(
        ordered_mapping(data), sort_keys=False, allow_unicode=True
    ).strip()


def prepare_dest(output_root: Path, name: str) -> Path:
    """Create a clean destination directory for a converted skill."""
    dest = output_root / name
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    return dest


def render_skill_md(frontmatter: dict[str, Any], body: str) -> str:
    body = body.lstrip("\n")
    if not body.endswith("\n"):
        body += "\n"
    return f"---\n{dump_frontmatter(frontmatter)}\n---\n\n{body}"


def link_stays_inside(root: Path, item: Path) -> bool:
    """True when ``item`` resolves to an existing path under ``root``.

    ``root`` should be resolved already. A link to nothing, or to a path on
    another drive, answers False.
    """
    try:
        item.resolve(strict=True).relative_to(root)
    except (OSError, ValueError):
        return False
    return True


def copy_skill_tree(
    source: Path,
    dest: Path,
    *,
    exclude: set[str] | None = None,
) -> list[str]:
    """Copy a skill's files into ``dest`` and name the links it did not follow.

    Symbolic links that point outside the skill folder, point nowhere or lead
    back into it are skipped and named in a warning. A repository could
    otherwise make a conversion copy a local file it never held into a
    harness folder. A link that stays inside the folder is copied as its
    target.
    """
    exclude = exclude or set()
    warnings: list[str] = []
    dest.mkdir(parents=True, exist_ok=True)
    root = source.resolve()
    pending: list[tuple[Path, Path, str, tuple[Path, ...]]] = [
        (source, dest, "", (root,))
    ]
    while pending:
        src_dir, dst_dir, prefix, ancestors = pending.pop()
        for item in sorted(src_dir.iterdir(), key=lambda path: path.name):
            if not prefix and (item.name in exclude or item.name.lower() == "skill.md"):
                continue
            shown = f"{prefix}{item.name}"
            child_ancestors = ancestors
            if item.is_symlink():
                try:
                    real = item.resolve(strict=True)
                except OSError:
                    warnings.append(
                        f"Skipped symbolic link {shown}: its target does not exist"
                    )
                    continue
                try:
                    real.relative_to(root)
                except ValueError:
                    warnings.append(
                        f"Skipped symbolic link {shown}: it points outside the "
                        "skill folder"
                    )
                    continue
                if item.is_dir():
                    if real in ancestors:
                        warnings.append(
                            f"Skipped symbolic link {shown}: it leads back into "
                            "the skill folder"
                        )
                        continue
                    child_ancestors = ancestors + (real,)
            target = dst_dir / item.name
            if item.is_dir():
                if target.exists():
                    shutil.rmtree(target)
                target.mkdir(parents=True, exist_ok=True)
                # Remember every directory entered, not only the ones reached
                # through a link: `sub/link -> sub` is a loop on the first hop,
                # and without `sub` here it was followed once before the link
                # inside it was refused.
                try:
                    entered = item.resolve(strict=True)
                except OSError:
                    entered = item
                pending.append(
                    (item, target, f"{shown}/", child_ancestors + (entered,))
                )
            else:
                shutil.copy2(item, target)
    return warnings


def normalize_reference_dirs(bundle: SkillBundle, dest: Path) -> list[str]:
    """Ensure reference materials live under references/ per spec."""
    warnings: list[str] = []
    ref_dir = dest / "references"
    legacy = dest / "reference"
    if legacy.is_dir() and not ref_dir.exists():
        legacy.rename(ref_dir)
        warnings.append(
            "Renamed reference/ → references/ for agentskills.io compatibility"
        )
    return warnings


def infer_tags(bundle: SkillBundle) -> list[str]:
    tags: set[str] = set()
    text = f"{bundle.name} {bundle.description} {bundle.body[:500]}".lower()
    keyword_map = {
        "python": ["python", "django", "fastapi", "pytest"],
        "javascript": ["javascript", "typescript", "react", "node"],
        "rust": ["rust", "cargo"],
        "go": [" golang", " go ", "go mod"],
        "security": ["security", "vulnerability", "owasp", "xss", "sql injection"],
        "testing": ["test", "tdd", "coverage", "e2e"],
        "git": ["git", "commit", "pull request", "merge"],
        "devops": ["docker", "kubernetes", "ci/cd", "deploy"],
        "review": ["code review", "review pr", "audit"],
    }
    for tag, keywords in keyword_map.items():
        if any(k in text for k in keywords):
            tags.add(tag)
    if bundle.source_format:
        tags.add(bundle.source_format.value)
    return sorted(tags)[:8]


def get_metadata_block(bundle: SkillBundle) -> dict[str, Any]:
    meta = bundle.frontmatter.get("metadata")
    return dict(meta) if isinstance(meta, dict) else {}


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result
