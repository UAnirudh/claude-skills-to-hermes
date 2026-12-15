"""The conversion cache on its own: misses, damage and the entry bound.

`doctor` and `diff` use the cache through `expected_files`, which
tests/test_doctor_cache.py covers from the outside. These tests call the
module's own functions, because most of what it does only happens when
something is wrong: an entry that cannot be read, a write that fails, a
temporary directory left by a killed run, or a platform whose cache directory
this machine never asks for.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from skill_bridge import cache
from skill_bridge.cli import main
from skill_bridge.models import AgentFormat

TARGET = AgentFormat.HERMES


@pytest.fixture
def package_root(tmp_path, monkeypatch):
    """Point the code digest at a package of the test's own making."""
    root = tmp_path / "pkg"
    root.mkdir()
    monkeypatch.setattr(cache, "__file__", str(root / "cache.py"))
    cache.code_digest.cache_clear()
    yield root
    cache.code_digest.cache_clear()


@pytest.mark.skipif(os.name != "nt", reason="pathlib cannot pose as Windows here")
def test_the_windows_cache_directory_prefers_local_app_data(tmp_path, monkeypatch):
    monkeypatch.delenv(cache.CACHE_ENV)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))

    assert cache.cache_root() == tmp_path / "local" / "skill-bridge" / "Cache"

    monkeypatch.delenv("LOCALAPPDATA")

    # Without LOCALAPPDATA the home directory decides, as it always did.
    assert cache.cache_root() == home / "AppData" / "Local" / "skill-bridge" / "Cache"


@pytest.mark.skipif(os.name == "nt", reason="pathlib cannot pose as POSIX here")
def test_the_cache_directory_on_macos_is_the_caches_folder(tmp_path, monkeypatch):
    monkeypatch.delenv(cache.CACHE_ENV)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(sys, "platform", "darwin")

    assert cache.cache_root() == home / "Library" / "Caches" / "skill-bridge"


@pytest.mark.skipif(os.name == "nt", reason="pathlib cannot pose as POSIX here")
def test_the_cache_directory_on_linux_follows_xdg(tmp_path, monkeypatch):
    monkeypatch.delenv(cache.CACHE_ENV)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    assert cache.cache_root() == tmp_path / "xdg" / "skill-bridge"

    monkeypatch.delenv("XDG_CACHE_HOME")

    assert cache.cache_root() == home / ".cache" / "skill-bridge"


def test_the_digest_covers_the_modules_and_skips_bytecode(package_root):
    module = package_root / "converter.py"
    module.write_bytes(b"code")
    bytecode = package_root / "__pycache__"
    bytecode.mkdir()
    (bytecode / "stale.py").write_bytes(b"not source")

    expected = hashlib.sha256()
    expected.update(b"converter.py\0")
    expected.update(b"code\0")

    # A .py file under __pycache__ is not source, so it never reaches the digest.
    assert cache.code_digest() == expected.hexdigest()


def test_an_unreadable_module_disables_the_cache(package_root):
    (package_root / "broken.py").mkdir()

    assert cache.code_digest() == ""
    # An unidentified converter never answers from, or writes to, the cache.
    assert cache.key_for("abc", TARGET) is None


def test_an_empty_source_hash_is_never_cached():
    assert cache.load("", TARGET) is None

    cache.store("", TARGET, {"SKILL.md": b"# demo\n"})

    assert not cache.cache_root().exists()


def test_a_stored_entry_keeps_nested_files():
    files = {"SKILL.md": b"# demo\n", "notes/extra.txt": b"more\n"}
    cache.store("abc", TARGET, files)

    assert cache.load("abc", TARGET) == files


def test_a_file_that_cannot_be_read_is_a_miss(monkeypatch):
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})
    real = Path.read_bytes

    def unreadable(self, *args, **kwargs):
        if self.name == "SKILL.md":
            raise OSError("unreadable")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", unreadable)

    assert cache.load("abc", TARGET) is None


def test_a_use_that_cannot_be_timestamped_still_reads(monkeypatch):
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})

    def no_utime(*args, **kwargs):
        raise OSError("read-only")

    monkeypatch.setattr(os, "utime", no_utime)

    # Failing to mark the entry as used is not a reason to convert again.
    assert cache.load("abc", TARGET) == {"SKILL.md": b"# demo\n"}


def test_a_complete_entry_is_never_rewritten():
    cache.store("abc", TARGET, {"SKILL.md": b"first\n"})
    cache.store("abc", TARGET, {"SKILL.md": b"second\n"})

    assert cache.load("abc", TARGET) == {"SKILL.md": b"first\n"}


def test_a_failed_write_leaves_nothing_behind(monkeypatch):
    def no_rename(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(cache.os, "rename", no_rename)

    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})

    assert cache.load("abc", TARGET) is None
    assert list(cache.cache_root().iterdir()) == []


def test_a_conversion_that_fails_is_a_problem_not_an_entry(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise ValueError("broken source")

    monkeypatch.setattr(cache, "convert_skill", broken)

    files, problem = cache.expected_files(tmp_path, TARGET, "abc")

    assert files is None
    assert problem == "could not re-convert the source (broken source)"
    assert not cache.cache_root().exists()


def test_unreadable_conversion_output_is_a_problem(tmp_path, monkeypatch):
    monkeypatch.setattr(
        cache,
        "convert_skill",
        lambda *args, **kwargs: SimpleNamespace(output_dir=tmp_path / "out"),
    )
    monkeypatch.setattr(cache, "tree_files", lambda root: None)

    files, problem = cache.expected_files(tmp_path, TARGET, "abc")

    assert files is None
    assert problem == "conversion output cannot be read"


def test_a_directory_that_cannot_be_listed_has_no_entries(tmp_path):
    assert cache._entries(tmp_path / "missing") == []


def test_sweep_drops_only_old_temporary_directories(tmp_path):
    stale = tmp_path / ".tmp-stale"
    stale.mkdir()
    fresh = tmp_path / ".tmp-fresh"
    fresh.mkdir()
    (tmp_path / "keep").mkdir()
    old = time.time() - cache._STALE_TMP_SECONDS - 60
    os.utime(stale, (old, old))

    cache._sweep(tmp_path)

    assert not stale.exists()
    assert fresh.exists()
    assert (tmp_path / "keep").exists()


def test_sweep_ignores_a_directory_it_cannot_read(tmp_path):
    # A cache that is not there yet is not a failure to clean up.
    cache._sweep(tmp_path / "missing")


def test_sweep_keeps_a_temporary_directory_it_cannot_inspect(tmp_path, monkeypatch):
    ghost = tmp_path / ".tmp-ghost"
    ghost.mkdir()
    real_stat = Path.stat

    def gone(self, *args, **kwargs):
        if self.name.startswith(cache._TMP_PREFIX):
            raise OSError("gone")
        return real_stat(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", gone)
        cache._sweep(tmp_path)

    assert ghost.exists()


def test_a_tree_size_counts_nested_files(tmp_path):
    entry = tmp_path / "entry"
    (entry / "notes").mkdir(parents=True)
    (entry / "SKILL.md").write_bytes(b"# demo\n")
    (entry / "notes" / "extra.txt").write_bytes(b"more\n")

    assert cache._tree_size(entry) == len(b"# demo\n") + len(b"more\n")


def test_a_tree_size_is_zero_when_the_files_cannot_be_inspected(tmp_path, monkeypatch):
    entry = tmp_path / "entry"
    entry.mkdir()
    (entry / "SKILL.md").write_bytes(b"# demo\n")

    def gone(self, *args, **kwargs):
        raise OSError("gone")

    monkeypatch.setattr(Path, "stat", gone)

    assert cache._tree_size(entry) == 0


def test_a_tree_size_is_zero_when_the_tree_cannot_be_walked(tmp_path, monkeypatch):
    entry = tmp_path / "entry"
    entry.mkdir()

    def gone(self, *args, **kwargs):
        raise OSError("gone")

    monkeypatch.setattr(Path, "rglob", gone)

    assert cache._tree_size(entry) == 0


def test_the_size_is_the_recorded_bytes_or_the_tree(tmp_path):
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})
    entry = cache._entries(cache.cache_root())[0]
    assert cache._size(entry) == len(b"# demo\n")

    # An entry with no manifest, or one whose count is not a number, is
    # measured by walking it instead.
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "SKILL.md").write_bytes(b"# demo\n")
    assert cache._size(plain) == len(b"# demo\n")

    manifest = plain / cache.MANIFEST
    manifest.write_text(json.dumps({"bytes": "lots"}), encoding="utf-8")
    assert cache._size(plain) == len(b"# demo\n") + manifest.stat().st_size


def _stale_entry(name: str = "0" * 64, *, target: str = "hermes") -> Path:
    """An entry written by another code digest, which no lookup can reach."""
    entry = cache.cache_root() / name
    entry.mkdir(parents=True)
    (entry / "SKILL.md").write_bytes(b"# old\n")
    (entry / cache.MANIFEST).write_text(
        json.dumps(
            {
                "key": name,
                "source": "abc",
                "target": target,
                "bytes": len(b"# old\n"),
                "code": "old-code",
            }
        ),
        encoding="utf-8",
    )
    return entry


def test_cache_list_reports_a_stored_conversion():
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})

    rows = cache.conversions()

    assert len(rows) == 1
    assert rows[0].target == "hermes"
    assert rows[0].current is True
    assert rows[0].bytes == len(b"# demo\n")


def test_cache_list_marks_an_entry_from_another_code_digest_stale(monkeypatch):
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})
    monkeypatch.setattr(cache, "code_digest", lambda: "new-code")

    rows = cache.conversions()

    assert rows[0].current is False


def test_cache_list_reports_checkouts_with_their_origin():
    checkout = cache.cache_root() / cache.GIT_DIR / "repo-1234"
    (checkout / ".git").mkdir(parents=True)
    (checkout / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://example.com/s.git\n', encoding="utf-8"
    )
    (checkout / "SKILL.md").write_bytes(b"# source\n")

    rows = cache.checkouts()

    assert [row.path for row in rows] == [checkout]
    assert rows[0].origin == "https://example.com/s.git"
    assert rows[0].bytes > 0


def test_cache_prune_removes_only_stale_entries():
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})
    stale = _stale_entry()

    removed, freed = cache.prune()

    assert [row.path for row in removed] == [stale]
    assert freed == len(b"# old\n")
    assert not stale.exists()
    rows = cache.conversions()
    assert len(rows) == 1 and rows[0].current


def test_cache_prune_all_removes_conversions_and_keeps_checkouts():
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})
    checkout = cache.cache_root() / cache.GIT_DIR / "repo-1234"
    (checkout / ".git").mkdir(parents=True)
    (checkout / "SKILL.md").write_bytes(b"# source\n")

    removed, _ = cache.prune(all_entries=True)

    assert len(removed) == 1
    assert cache.conversions() == []
    assert (checkout / "SKILL.md").exists()


def test_cache_prune_dry_run_deletes_nothing():
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})
    stale = _stale_entry()

    removed, freed = cache.prune(dry_run=True)

    assert [row.path for row in removed] == [stale]
    assert freed > 0
    assert stale.exists()


def test_cache_list_and_prune_commands_report_and_delete():
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})
    stale = _stale_entry()

    listed = CliRunner().invoke(main, ["cache", "list"])

    assert listed.exit_code == 0, listed.output
    assert "hermes" in listed.output
    assert "current" in listed.output
    assert "stale" in listed.output
    assert "No git checkouts" in listed.output

    dry = CliRunner().invoke(main, ["cache", "prune", "--dry-run"])

    printed = " ".join(dry.output.split())
    assert dry.exit_code == 0, dry.output
    assert "would remove hermes" in printed
    assert "Would remove 1 conversion(s)" in printed
    assert stale.exists()

    real = CliRunner().invoke(main, ["cache", "prune"])

    printed = " ".join(real.output.split())
    assert real.exit_code == 0, real.output
    assert "Removed 1 conversion(s)" in printed
    assert not stale.exists()
    assert len(cache.conversions()) == 1


def test_cache_prune_command_keeps_a_checkout_and_says_so():
    cache.store("abc", TARGET, {"SKILL.md": b"# demo\n"})
    checkout = cache.cache_root() / cache.GIT_DIR / "repo-1234"
    (checkout / ".git").mkdir(parents=True)

    result = CliRunner().invoke(main, ["cache", "prune", "--all"])

    printed = " ".join(result.output.split())
    assert result.exit_code == 0, result.output
    assert "Removed 1 conversion(s)" in printed
    assert "Kept 1 git checkout(s)" in printed
    assert (checkout / ".git").is_dir()


def test_eviction_treats_a_vanished_entry_as_the_oldest(monkeypatch, tmp_path):
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "SKILL.md").write_bytes(b"0123456789")
    gone = tmp_path / "gone"
    monkeypatch.setattr(cache, "MAX_BYTES", 5)
    monkeypatch.setattr(cache, "_entries", lambda root: [kept, gone])

    cache._evict(tmp_path)

    # The entry that cannot be inspected sorts first, so the real one stays.
    assert kept.exists()
