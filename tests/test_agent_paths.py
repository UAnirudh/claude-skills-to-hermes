"""Paths, detection and the platform label in ``agent_paths``."""

from __future__ import annotations

import types

import pytest

from skill_bridge import agent_paths
from skill_bridge.agent_paths import detect_installed_agents, platform_label
from skill_bridge.models import AgentFormat


class StubExporter:
    """An exporter whose install subdir is the same on every platform."""

    global_skill_subdir = None
    default_output_subdir = ".stub-skills"


def test_a_format_without_an_exporter_is_skipped(monkeypatch, tmp_path):
    """A harness in the enum with no registered exporter must not stop the scan."""
    home = tmp_path / "home"
    (home / StubExporter.default_output_subdir).mkdir(parents=True)
    monkeypatch.setattr(agent_paths, "user_home", lambda: home)

    def get_exporter(fmt):
        if fmt is AgentFormat.DEVIN:
            raise KeyError(f"No exporter registered for {fmt.value}")
        return StubExporter()

    monkeypatch.setattr(agent_paths, "get_exporter", get_exporter)

    found = detect_installed_agents()

    assert AgentFormat.DEVIN not in found
    assert AgentFormat.GENERIC not in found
    assert found[AgentFormat.HERMES] == home / ".stub-skills"
    assert len(found) == len(AgentFormat) - 2


def test_a_format_without_an_exporter_is_skipped_for_one_project(monkeypatch, tmp_path):
    project = tmp_path / "project"
    (project / StubExporter.default_output_subdir).mkdir(parents=True)

    def get_exporter(fmt):
        if fmt is AgentFormat.AMP:
            raise KeyError(f"No exporter registered for {fmt.value}")
        return StubExporter()

    monkeypatch.setattr(agent_paths, "get_exporter", get_exporter)

    found = detect_installed_agents(scope="project", project=project)

    assert AgentFormat.AMP not in found
    assert found[AgentFormat.CODEX] == (project / ".stub-skills").resolve()


@pytest.mark.parametrize(
    ("platform", "label"),
    [
        ("win32", "windows"),
        ("darwin", "macos"),
        ("linux", "linux"),
        ("freebsd14", "linux"),
    ],
)
def test_platform_label_names_the_platform(monkeypatch, platform, label):
    monkeypatch.setattr(agent_paths, "sys", types.SimpleNamespace(platform=platform))

    assert platform_label() == label
