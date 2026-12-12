"""Hermes output: platform fields, the config stub, and section defaults."""

from __future__ import annotations

from pathlib import Path

import yaml

from skill_bridge.formats.base import get_exporter, load_exporters
from skill_bridge.formats.hermes import ensure_hermes_sections
from skill_bridge.models import AgentFormat
from skill_bridge.parser import load_skill, parse_frontmatter


def write_skill(
    root: Path,
    frontmatter: str,
    body: str = "# Demo\n\nDo the work.\n",
) -> Path:
    skill = root / "demo"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        f"---\n{frontmatter}---\n\n{body}", encoding="utf-8"
    )
    return skill


def export(skill: Path, out: Path, **kwargs):
    load_exporters()
    return get_exporter(AgentFormat.HERMES).export(load_skill(skill), out, **kwargs)


def frontmatter_of(skill_dir: Path) -> dict:
    return parse_frontmatter((skill_dir / "SKILL.md").read_text(encoding="utf-8"))[0]


def test_a_source_platform_list_is_written_through(tmp_path):
    skill = write_skill(
        tmp_path / "src",
        "name: demo\n"
        "description: Demo skill that targets two named platforms.\n"
        "platforms:\n"
        "  - macos\n"
        "  - linux\n",
    )

    result = export(skill, tmp_path / "out")

    assert frontmatter_of(result.output_dir)["platforms"] == ["macos", "linux"]


def test_a_second_export_replaces_the_old_directory(tmp_path):
    skill = write_skill(
        tmp_path / "src",
        "name: demo\ndescription: Demo skill that is exported twice in a row.\n",
    )
    out = tmp_path / "out"

    first = export(skill, out)
    stale = first.output_dir / "STALE.md"
    stale.write_text("left over from the first export\n", encoding="utf-8")

    second = export(skill, out)

    assert not stale.exists()
    assert (second.output_dir / "SKILL.md").is_file()


def test_hermes_config_metadata_writes_a_placeholder_file(tmp_path):
    skill = write_skill(
        tmp_path / "src",
        "name: demo\n"
        "description: Demo skill that asks Hermes for a config block.\n"
        "metadata:\n"
        "  hermes:\n"
        "    config:\n"
        "      theme: dark\n",
    )

    result = export(skill, tmp_path / "out")

    config = yaml.safe_load((result.output_dir / "config.yaml").read_text("utf-8"))
    assert config == {"settings": {}}
    assert "Created placeholder config.yaml for Hermes config metadata" in (
        result.warnings
    )


def test_a_shipped_config_file_is_not_overwritten(tmp_path):
    skill = write_skill(
        tmp_path / "src",
        "name: demo\n"
        "description: Demo skill that ships its own Hermes config file.\n"
        "metadata:\n"
        "  hermes:\n"
        "    config:\n"
        "      theme: dark\n",
    )
    mine = "settings:\n  theme: dark\n"
    (skill / "config.yaml").write_text(mine, encoding="utf-8")

    result = export(skill, tmp_path / "out")

    assert (result.output_dir / "config.yaml").read_text("utf-8") == mine
    assert not any("placeholder" in w for w in result.warnings)


def test_a_body_with_a_steps_heading_gets_no_extra_section(tmp_path):
    body = "# Demo\n\n## When to Use\n\nOn request.\n\n## Procedure\n\n1. Do it.\n"

    kept, warnings = ensure_hermes_sections(body)

    assert kept == body
    assert warnings == []


def test_export_can_skip_the_section_defaults(tmp_path):
    skill = write_skill(
        tmp_path / "src",
        "name: demo\ndescription: Demo skill exported without section defaults.\n",
    )

    result = export(skill, tmp_path / "out", add_sections=False)

    text = (result.output_dir / "SKILL.md").read_text(encoding="utf-8")
    assert "## When to Use" not in text
    assert result.warnings == []
