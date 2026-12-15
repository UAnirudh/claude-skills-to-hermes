"""Tests for the provenance marker helpers.

These cover the paths a normal sync does not reach: a broken marker, a source
that cannot be read, a path with no common ancestor, and a blessing that has to
work without its source.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from pathlib import Path

import pytest

from skill_bridge import provenance
from skill_bridge.models import AgentFormat
from skill_bridge.provenance import (
    bless_marker,
    is_bridge_generated,
    marker_path,
    package_version,
    read_marker,
    resolve_source,
    tree_files,
    tree_hash,
    write_marker,
)


def test_package_version_falls_back_outside_an_install(monkeypatch):
    import importlib.metadata

    def missing(name):
        raise PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)

    assert package_version() == "0.0.0"


def test_package_version_reports_the_installed_version():
    # The suite runs with the package installed, so this is a real lookup.
    assert package_version() == installed_version("skill-bridge")


def test_read_marker_ignores_a_marker_that_is_not_json(tmp_path):
    skill = tmp_path / "demo"
    skill.mkdir()
    marker_path(skill).write_text("{not json", encoding="utf-8")

    assert read_marker(skill) == {}


def test_tree_files_reports_none_when_a_file_cannot_be_read(tmp_path, monkeypatch):
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("body", encoding="utf-8")

    def unreadable(self):
        raise OSError("denied")

    monkeypatch.setattr(Path, "read_bytes", unreadable)

    assert tree_files(skill) is None


def test_a_source_with_no_common_ancestor_gets_no_relative_path(tmp_path, monkeypatch):
    copy = tmp_path / "out" / "demo"
    copy.mkdir(parents=True)

    def no_common_ancestor(paths):
        raise ValueError("different drives on Windows")

    monkeypatch.setattr(provenance.os.path, "commonpath", no_common_ancestor)

    write_marker(
        copy,
        source_format=AgentFormat.GENERIC,
        target_format=AgentFormat.HERMES,
        source_path=tmp_path / "src" / "demo",
    )

    marker = read_marker(copy)
    assert Path(marker["source-path"]).is_absolute()
    assert "source-rel" not in marker


def test_the_recorded_path_is_used_when_it_still_exists(tmp_path):
    source = tmp_path / "src" / "demo"
    source.mkdir(parents=True)
    copy = tmp_path / "out" / "demo"
    copy.mkdir(parents=True)

    assert resolve_source(copy, {"source-path": str(source)}) == source


def test_a_relative_recorded_path_cannot_prove_anything(tmp_path):
    copy = tmp_path / "out" / "demo"
    copy.mkdir(parents=True)

    # "gone" would only mean "gone relative to wherever sync ran".
    assert resolve_source(copy, {"source-path": "src/demo"}) is None


def test_a_single_component_relative_path_finds_nothing(tmp_path):
    copy = tmp_path / "out" / "demo"
    copy.mkdir(parents=True)
    marker = {
        "source-path": str(tmp_path / "gone" / "demo"),
        "source-rel": "demo",
    }

    # Nothing to walk to, so the recorded (missing) path is still the answer.
    assert resolve_source(copy, marker) == tmp_path / "gone" / "demo"


def test_a_source_without_a_fingerprint_is_matched_by_position(tmp_path):
    copy = tmp_path / "repo" / "out" / "demo"
    copy.mkdir(parents=True)
    candidate = tmp_path / "repo" / "src" / "demo"
    candidate.mkdir(parents=True)
    (candidate / "SKILL.md").write_text("body", encoding="utf-8")
    marker = {
        "source-path": str(tmp_path / "gone" / "demo"),
        "source-rel": "src/demo",
    }

    assert resolve_source(copy, marker) == candidate


def test_the_nearest_candidate_wins_when_no_fingerprint_matches(tmp_path):
    copy = tmp_path / "repo" / "out" / "demo"
    copy.mkdir(parents=True)
    near = tmp_path / "repo" / "src" / "demo"
    near.mkdir(parents=True)
    far = tmp_path / "src" / "demo"
    far.mkdir(parents=True)
    (near / "SKILL.md").write_text("near", encoding="utf-8")
    (far / "SKILL.md").write_text("far", encoding="utf-8")
    marker = {
        "source-path": str(tmp_path / "gone" / "demo"),
        "source-rel": "src/demo",
        "source-sha": "0" * 64,
    }

    # The copy changed since it was written, so the hash cannot match. The
    # closest candidate is still the best answer, and it is not overwritten by
    # the one further up.
    assert resolve_source(copy, marker) == near


def test_an_unreadable_candidate_is_skipped_when_relocating(tmp_path, monkeypatch):
    copy = tmp_path / "repo" / "out" / "demo"
    copy.mkdir(parents=True)
    candidate = tmp_path / "repo" / "src" / "demo"
    candidate.mkdir(parents=True)

    def unreadable(path):
        raise OSError("denied")

    monkeypatch.setattr(provenance, "tree_hash", unreadable)

    marker = {
        "source-path": str(tmp_path / "gone" / "demo"),
        "source-rel": "src/demo",
        "source-sha": "abc",
    }

    assert resolve_source(copy, marker) == candidate


def test_write_marker_does_nothing_for_a_directory_that_is_gone(tmp_path):
    missing = tmp_path / "gone" / "demo"

    result = write_marker(missing, source_format=None, target_format=AgentFormat.HERMES)

    assert result == marker_path(missing)
    assert not result.exists()


def test_bless_leaves_a_hand_written_skill_alone(tmp_path):
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("body", encoding="utf-8")

    assert bless_marker(skill) == marker_path(skill)
    assert not marker_path(skill).exists()
    assert is_bridge_generated(skill) is False


def test_bless_without_a_source_fingerprints_only_the_copy(tmp_path):
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("body", encoding="utf-8")
    write_marker(
        skill,
        source_format=AgentFormat.GENERIC,
        target_format=AgentFormat.HERMES,
        source_hash="recorded-source",
    )

    bless_marker(skill)

    marker = read_marker(skill)
    assert marker["output-sha"] == tree_hash(skill)
    # The source was not given, so its recorded fingerprint stays as it was.
    assert marker["source-sha"] == "recorded-source"
    assert marker["local-changes"] is True
    assert "accepted-at" in marker


def test_bless_still_works_when_the_source_cannot_be_read(tmp_path, monkeypatch):
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("body", encoding="utf-8")
    source = tmp_path / "src" / "demo"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("body", encoding="utf-8")
    write_marker(
        skill,
        source_format=AgentFormat.GENERIC,
        target_format=AgentFormat.HERMES,
    )
    real_tree_hash = provenance.tree_hash

    def hashing(path):
        if Path(path) == source:
            raise OSError("denied")
        return real_tree_hash(path)

    monkeypatch.setattr(provenance, "tree_hash", hashing)

    bless_marker(skill, source=source)

    marker = read_marker(skill)
    assert marker["output-sha"] == real_tree_hash(skill)
    assert "source-sha" not in marker
    assert marker["local-changes"] is True


def test_tree_hash_and_files_ignore_a_link_outside_the_skill(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("ONE\n", encoding="utf-8")
    skill = tmp_path / "skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: s\n---\n\nBody\n", encoding="utf-8")
    try:
        (skill / "leak.md").symlink_to(outside)
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")

    first = tree_hash(skill)
    outside.write_text("TWO\n", encoding="utf-8")

    assert tree_hash(skill) == first
    assert "leak.md" not in (tree_files(skill) or {})
