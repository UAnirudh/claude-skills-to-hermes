from pathlib import Path

import pytest
from click.testing import CliRunner

from skill_bridge import converter
from skill_bridge.cli import main
from skill_bridge.converter import convert_skill, plan_skill, preflight_existing
from skill_bridge.formats.base import all_exporters, load_exporters
from skill_bridge.models import AgentFormat
from skill_bridge.parser import load_skill, parse_frontmatter
from skill_bridge.provenance import MARKER_FILENAME
from skill_bridge.validator import validate_skill

EXAMPLE = (
    Path(__file__).resolve().parent.parent
    / "examples"
    / "source-claude-code"
    / "code-review"
)


def test_parse_frontmatter():
    text = EXAMPLE.joinpath("SKILL.md").read_text(encoding="utf-8")
    fm, body = parse_frontmatter(text)
    assert fm["name"] == "code-review"
    assert "Review code" in fm["description"]
    assert "# Code Review" in body


def test_load_skill():
    bundle = load_skill(EXAMPLE)
    assert bundle.name == "code-review"
    assert bundle.source_format == AgentFormat.CLAUDE_CODE
    assert "references" in bundle.supporting_dirs() or (EXAMPLE / "references").is_dir()


def test_validate_skill():
    bundle = load_skill(EXAMPLE)
    report = validate_skill(bundle, strict_dir_name=True)
    assert report.ok


@pytest.mark.parametrize(
    "fmt",
    [
        AgentFormat.HERMES,
        AgentFormat.CODEX,
        AgentFormat.CURSOR,
        AgentFormat.CLAUDE_CODE,
        AgentFormat.OPENAGENTS,
    ],
)
def test_convert_to_formats(fmt, tmp_path):
    out = tmp_path / fmt.value
    result = convert_skill(EXAMPLE, fmt, out)
    skill_md = result.output_dir / "SKILL.md"
    assert skill_md.is_file()
    text = skill_md.read_text(encoding="utf-8")
    assert "name: code-review" in text
    assert "description:" in text
    assert "# Code Review" in text


def test_a_plan_lists_the_files_a_conversion_would_write(tmp_path):
    out = tmp_path / "tgt"

    plan = plan_skill(EXAMPLE, AgentFormat.HERMES, out)

    assert plan.skill_name == "code-review"
    assert plan.output_dir == out / "code-review"
    assert Path("SKILL.md") in plan.files
    # Names relative to the copy, so a reader can print them under its folder.
    assert all(not name.is_absolute() for name in plan.files)


def test_a_plan_writes_nothing_and_creates_no_output_folder(tmp_path):
    out = tmp_path / "tgt"

    plan_skill(EXAMPLE, AgentFormat.HERMES, out)

    assert not out.exists()
    assert list(tmp_path.iterdir()) == []


def test_a_plan_lists_what_a_real_run_writes(tmp_path):
    planned = plan_skill(EXAMPLE, AgentFormat.HERMES, tmp_path / "dry")
    written = convert_skill(
        EXAMPLE, AgentFormat.HERMES, tmp_path / "real", validate=False
    )

    real = sorted(
        path.relative_to(written.output_dir)
        for path in written.output_dir.rglob("*")
        if path.is_file()
    )
    # The marker is the conversion's own bookkeeping, not the copy it exports.
    assert planned.files == [name for name in real if name.name != MARKER_FILENAME]


def test_a_plan_leaves_no_staging_directory_behind(tmp_path, monkeypatch):
    holders: list[Path] = []
    make_holder = converter.tempfile.mkdtemp

    def record(*args, **kwargs):
        holder = Path(make_holder(*args, **kwargs))
        holders.append(holder)
        return str(holder)

    monkeypatch.setattr(converter.tempfile, "mkdtemp", record)

    plan_skill(EXAMPLE, AgentFormat.HERMES, tmp_path / "tgt")

    assert holders
    assert not any(holder.exists() for holder in holders)


def test_a_plan_says_when_a_copy_is_already_there(tmp_path):
    out = tmp_path / "tgt"
    convert_skill(EXAMPLE, AgentFormat.HERMES, out, validate=False)

    plan = plan_skill(EXAMPLE, AgentFormat.HERMES, out)

    assert plan.existing is not None
    assert plan.existing.path == plan.output_dir
    # Ours, untouched since it was converted: a plain refresh.
    assert plan.existing.generated
    assert not plan.existing.edited


def test_a_plan_sees_a_copy_edited_by_hand(tmp_path):
    out = tmp_path / "tgt"
    written = convert_skill(EXAMPLE, AgentFormat.HERMES, out, validate=False)
    skill_md = written.output_dir / "SKILL.md"
    skill_md.write_text(
        skill_md.read_text(encoding="utf-8") + "\n# mine\n", encoding="utf-8"
    )

    plan = plan_skill(EXAMPLE, AgentFormat.HERMES, out)

    assert plan.existing is not None
    assert plan.existing.generated
    assert plan.existing.edited


def test_a_plan_sees_a_hand_written_skill_in_the_way(tmp_path):
    out = tmp_path / "tgt"
    hand = out / "code-review"
    hand.mkdir(parents=True)
    (hand / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    plan = plan_skill(EXAMPLE, AgentFormat.HERMES, out)

    assert plan.existing is not None
    assert not plan.existing.generated
    assert not plan.existing.edited


def test_a_plan_with_nothing_there_replaces_nothing(tmp_path):
    plan = plan_skill(EXAMPLE, AgentFormat.HERMES, tmp_path / "tgt")

    assert plan.existing is None


def test_convert_dry_run_says_it_would_replace_a_hand_edited_copy(tmp_path):
    out = tmp_path / "out"
    args = ["convert", str(EXAMPLE), "--to", "hermes", "--output", str(out)]
    assert CliRunner().invoke(main, args).exit_code == 0
    skill_md = out / ".hermes" / "skills" / "code-review" / "SKILL.md"
    edited = skill_md.read_text(encoding="utf-8") + "\n# edited by hand\n"
    skill_md.write_text(edited, encoding="utf-8")

    result = CliRunner().invoke(main, [*args, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "edited by hand" in result.output
    # Said, not done: the copy still holds the edit afterwards.
    assert skill_md.read_text(encoding="utf-8") == edited


def test_convert_dry_run_says_a_plain_refresh_would_replace_the_copy(tmp_path):
    out = tmp_path / "out"
    args = ["convert", str(EXAMPLE), "--to", "hermes", "--output", str(out)]
    assert CliRunner().invoke(main, args).exit_code == 0

    result = CliRunner().invoke(main, [*args, "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "replaces the copy converted there" in result.output
    assert "hand-written" not in result.output


def test_convert_refuses_to_replace_a_hand_written_skill(tmp_path):
    out = tmp_path / "out"
    hand = out / ".hermes" / "skills" / "code-review"
    hand.mkdir(parents=True)
    mine = hand / "SKILL.md"
    mine.write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["convert", str(EXAMPLE), "--to", "hermes", "--output", str(out)]
    )

    assert result.exit_code == 1, result.output
    assert "--force" in result.output
    # Refused, not done: the hand-written skill is still the one there.
    assert "# Mine" in mine.read_text(encoding="utf-8")


def test_convert_refuses_to_replace_a_copy_edited_by_hand(tmp_path):
    out = tmp_path / "out"
    args = ["convert", str(EXAMPLE), "--to", "hermes", "--output", str(out)]
    assert CliRunner().invoke(main, args).exit_code == 0
    skill_md = out / ".hermes" / "skills" / "code-review" / "SKILL.md"
    edited = skill_md.read_text(encoding="utf-8") + "\n# mine too\n"
    skill_md.write_text(edited, encoding="utf-8")

    result = CliRunner().invoke(main, args)

    assert result.exit_code == 1, result.output
    assert "--force" in result.output
    # Refused, not done: the edit is still in the copy.
    assert skill_md.read_text(encoding="utf-8") == edited


def test_convert_force_replaces_a_hand_written_skill(tmp_path):
    out = tmp_path / "out"
    hand = out / ".hermes" / "skills" / "code-review"
    hand.mkdir(parents=True)
    skill_md = hand / "SKILL.md"
    skill_md.write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main,
        [
            "convert",
            str(EXAMPLE),
            "--to",
            "hermes",
            "--output",
            str(out),
            "--force",
        ],
    )

    assert result.exit_code == 0, result.output
    text = skill_md.read_text(encoding="utf-8")
    assert "# Code Review" in text
    assert "# Mine" not in text


def test_convert_force_replaces_a_copy_edited_by_hand(tmp_path):
    out = tmp_path / "out"
    args = ["convert", str(EXAMPLE), "--to", "hermes", "--output", str(out)]
    assert CliRunner().invoke(main, args).exit_code == 0
    skill_md = out / ".hermes" / "skills" / "code-review" / "SKILL.md"
    skill_md.write_text(
        skill_md.read_text(encoding="utf-8") + "\n# mine too\n", encoding="utf-8"
    )

    result = CliRunner().invoke(main, [*args, "--force"])

    assert result.exit_code == 0, result.output
    assert "# mine too" not in skill_md.read_text(encoding="utf-8")


def test_preflight_checks_the_destination_without_exporting(tmp_path, monkeypatch):
    load_exporters()

    def refuse(*args, **kwargs):
        raise AssertionError("preflight exported a skill")

    for exporter in all_exporters():
        monkeypatch.setattr(exporter, "export", refuse)

    assert preflight_existing([EXAMPLE], tmp_path / "out") == []


def test_preflight_finds_what_every_exporter_would_replace(tmp_path):
    load_exporters()
    for exporter in all_exporters():
        fmt = exporter.format_id
        out = tmp_path / fmt.value
        written = convert_skill(EXAMPLE, fmt, out, validate=False)
        skill_md = written.output_dir / "SKILL.md"
        skill_md.write_text(
            skill_md.read_text(encoding="utf-8") + "\n# mine\n", encoding="utf-8"
        )

        refusals = preflight_existing([EXAMPLE], out)

        assert [existing.path for existing in refusals] == [written.output_dir]


def test_convert_force_says_it_replaced_a_hand_written_skill(tmp_path):
    out = tmp_path / "out"
    hand = out / ".hermes" / "skills" / "code-review"
    hand.mkdir(parents=True)
    (hand / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main,
        [
            "convert",
            str(EXAMPLE),
            "--to",
            "hermes",
            "--output",
            str(out),
            "--force",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "replaced a hand-written skill" in result.output


def test_convert_force_says_it_replaced_a_hand_edited_copy(tmp_path):
    out = tmp_path / "out"
    args = ["convert", str(EXAMPLE), "--to", "hermes", "--output", str(out)]
    assert CliRunner().invoke(main, args).exit_code == 0
    skill_md = out / ".hermes" / "skills" / "code-review" / "SKILL.md"
    skill_md.write_text(
        skill_md.read_text(encoding="utf-8") + "\n# mine too\n", encoding="utf-8"
    )

    result = CliRunner().invoke(main, [*args, "--force"])

    assert result.exit_code == 0, result.output
    assert "replaced a copy edited by hand" in result.output


def test_convert_checks_every_destination_before_writing_any(tmp_path):
    src = tmp_path / "src"
    for name in ("early", "late"):
        skill = src / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: A skill called {name}.\n---\n\n"
            f"# {name}\n",
            encoding="utf-8",
        )
    out = tmp_path / "out"
    late = out / ".hermes" / "skills" / "late"
    late.mkdir(parents=True)
    (late / "SKILL.md").write_text(
        "---\nname: late\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["convert", str(src), "--to", "hermes", "--output", str(out)]
    )

    assert result.exit_code == 1, result.output
    assert "--force" in result.output
    # Refused before writing: the skill that sorts first is not converted.
    assert not (out / ".hermes" / "skills" / "early").exists()
    assert "# Mine" in (late / "SKILL.md").read_text(encoding="utf-8")


def test_convert_dry_run_reports_the_files_without_writing(tmp_path):
    out = tmp_path / "out"

    result = CliRunner().invoke(
        main,
        [
            "convert",
            str(EXAMPLE),
            "--to",
            "hermes",
            "--output",
            str(out),
            "--dry-run",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "would" in result.output
    assert "SKILL.md" in result.output
    # The console folds a long path across lines; the path itself is whole.
    printed = "".join(result.output.split())
    assert str(out / ".hermes" / "skills" / "code-review") in printed
    assert "Would write" in result.output
    assert not out.exists()


def test_reverse_refuses_to_replace_a_hand_written_skill(tmp_path):
    src = tmp_path / "hermes" / "code-review"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Source.\n---\n\n# Source\n",
        encoding="utf-8",
    )
    tgt = tmp_path / "claude"
    hand = tgt / "code-review"
    hand.mkdir(parents=True)
    mine = hand / "SKILL.md"
    mine.write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main,
        [
            "reverse",
            "--from",
            "hermes",
            "--to",
            "claude-code",
            "--from-path",
            str(tmp_path / "hermes"),
            "--to-path",
            str(tgt),
        ],
    )

    assert result.exit_code == 1, result.output
    assert "--force" in result.output
    assert "# Mine" in mine.read_text(encoding="utf-8")


def test_reverse_force_replaces_a_hand_written_skill(tmp_path):
    src = tmp_path / "hermes" / "code-review"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Source.\n---\n\n# Source\n",
        encoding="utf-8",
    )
    tgt = tmp_path / "claude"
    hand = tgt / "code-review"
    hand.mkdir(parents=True)
    mine = hand / "SKILL.md"
    mine.write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main,
        [
            "reverse",
            "--from",
            "hermes",
            "--to",
            "claude-code",
            "--from-path",
            str(tmp_path / "hermes"),
            "--to-path",
            str(tgt),
            "--force",
        ],
    )

    assert result.exit_code == 0, result.output
    text = mine.read_text(encoding="utf-8")
    assert "# Source" in text
    assert "# Mine" not in text


def test_batch_refuses_to_replace_a_hand_written_skill(tmp_path):
    src = tmp_path / "src" / "code-review"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Source.\n---\n\n# Source\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    hand = out / "hermes" / ".hermes" / "skills" / "code-review"
    hand.mkdir(parents=True)
    mine = hand / "SKILL.md"
    mine.write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["batch", str(tmp_path / "src"), "--to", "hermes", "-o", str(out)]
    )

    assert result.exit_code == 1, result.output
    assert "--force" in result.output
    assert "# Mine" in mine.read_text(encoding="utf-8")


def test_batch_force_replaces_a_hand_written_skill(tmp_path):
    src = tmp_path / "src" / "code-review"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Source.\n---\n\n# Source\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    hand = out / "hermes" / ".hermes" / "skills" / "code-review"
    hand.mkdir(parents=True)
    mine = hand / "SKILL.md"
    mine.write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main,
        [
            "batch",
            str(tmp_path / "src"),
            "--to",
            "hermes",
            "-o",
            str(out),
            "--force",
        ],
    )

    assert result.exit_code == 0, result.output
    text = mine.read_text(encoding="utf-8")
    assert "# Source" in text
    assert "# Mine" not in text


def test_reverse_checks_every_destination_before_writing_any(tmp_path):
    src = tmp_path / "hermes"
    for name in ("early", "late"):
        skill = src / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: A skill called {name}.\n---\n\n"
            f"# {name}\n",
            encoding="utf-8",
        )
    tgt = tmp_path / "claude"
    late = tgt / "late"
    late.mkdir(parents=True)
    (late / "SKILL.md").write_text(
        "---\nname: late\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main,
        [
            "reverse",
            "--from",
            "hermes",
            "--to",
            "claude-code",
            "--from-path",
            str(src),
            "--to-path",
            str(tgt),
        ],
    )

    assert result.exit_code == 1, result.output
    assert "--force" in result.output
    # Refused before writing: the skill that sorts first is not converted.
    assert not (tgt / "early").exists()
    assert "# Mine" in (late / "SKILL.md").read_text(encoding="utf-8")


def test_batch_checks_every_destination_before_writing_any(tmp_path):
    src = tmp_path / "src"
    for name in ("early", "late"):
        skill = src / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: A skill called {name}.\n---\n\n"
            f"# {name}\n",
            encoding="utf-8",
        )
    out = tmp_path / "out"
    late = out / "hermes" / ".hermes" / "skills" / "late"
    late.mkdir(parents=True)
    (late / "SKILL.md").write_text(
        "---\nname: late\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main, ["batch", str(src), "--to", "hermes", "-o", str(out)]
    )

    assert result.exit_code == 1, result.output
    assert "--force" in result.output
    # Refused before writing: the skill that sorts first is not converted.
    assert not (out / "hermes" / ".hermes" / "skills" / "early").exists()
    assert "# Mine" in (late / "SKILL.md").read_text(encoding="utf-8")


def _two_skills_with_one_name(root: Path) -> Path:
    """A tree whose two subdirectories both call their skill ``code-review``."""
    for folder in ("a", "b"):
        skill = root / folder
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\nname: code-review\ndescription: One of two copies.\n---\n\n"
            f"# From {folder}\n",
            encoding="utf-8",
        )
    return root


def test_convert_refuses_two_skills_that_land_in_one_folder(tmp_path):
    src = _two_skills_with_one_name(tmp_path / "src")
    out = tmp_path / "out"

    result = CliRunner().invoke(
        main, ["convert", str(src), "--to", "hermes", "--output", str(out)]
    )

    assert result.exit_code == 1, result.output
    # Rich folds the long line, so compare on the text without its spacing.
    assert "bothconverttothesamefolder" in "".join(result.output.split())
    # Refused before writing: the second would replace the first.
    assert not (out / ".hermes" / "skills" / "code-review").exists()


def test_batch_refuses_two_skills_that_land_in_one_folder(tmp_path):
    src = _two_skills_with_one_name(tmp_path / "src")
    out = tmp_path / "out"

    result = CliRunner().invoke(
        main,
        ["batch", str(src), "--to", "hermes", "-o", str(out), "--force"],
    )

    assert result.exit_code == 1, result.output
    assert "bothconverttothesamefolder" in "".join(result.output.split())
    # --force cannot pick one of them, so nothing is converted.
    assert not (out / "hermes" / ".hermes" / "skills" / "code-review").exists()


def test_reverse_refuses_two_skills_that_land_in_one_folder(tmp_path):
    src = _two_skills_with_one_name(tmp_path / "hermes")
    tgt = tmp_path / "claude"

    result = CliRunner().invoke(
        main,
        [
            "reverse",
            "--from",
            "hermes",
            "--to",
            "claude-code",
            "--from-path",
            str(src),
            "--to-path",
            str(tgt),
        ],
    )

    assert result.exit_code == 1, result.output
    assert "bothconverttothesamefolder" in "".join(result.output.split())
    assert not (tgt / "code-review").exists()


def test_convert_dry_run_refuses_two_skills_that_land_in_one_folder(tmp_path):
    src = _two_skills_with_one_name(tmp_path / "src")
    out = tmp_path / "out"

    result = CliRunner().invoke(
        main,
        ["convert", str(src), "--to", "hermes", "-o", str(out), "--dry-run"],
    )

    assert result.exit_code == 1, result.output
    assert "bothconverttothesamefolder" in "".join(result.output.split())
    assert not out.exists()


def test_batch_dry_run_refuses_two_skills_that_land_in_one_folder(tmp_path):
    src = _two_skills_with_one_name(tmp_path / "src")
    out = tmp_path / "out"

    result = CliRunner().invoke(
        main,
        ["batch", str(src), "--to", "hermes", "-o", str(out), "--dry-run"],
    )

    assert result.exit_code == 1, result.output
    assert "bothconverttothesamefolder" in "".join(result.output.split())
    assert not out.exists()


def test_reverse_dry_run_refuses_two_skills_that_land_in_one_folder(tmp_path):
    src = _two_skills_with_one_name(tmp_path / "hermes")
    tgt = tmp_path / "claude"

    result = CliRunner().invoke(
        main,
        [
            "reverse",
            "--from",
            "hermes",
            "--to",
            "claude-code",
            "--from-path",
            str(src),
            "--to-path",
            str(tgt),
            "--dry-run",
        ],
    )

    assert result.exit_code == 1, result.output
    assert "bothconverttothesamefolder" in "".join(result.output.split())
    assert not tgt.exists()


def test_reverse_dry_run_reports_the_files_without_writing(tmp_path):
    src = tmp_path / "hermes" / "code-review"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Source.\n---\n\n# Source\n",
        encoding="utf-8",
    )
    tgt = tmp_path / "claude"

    result = CliRunner().invoke(
        main,
        [
            "reverse",
            "--from",
            "hermes",
            "--to",
            "claude-code",
            "--from-path",
            str(tmp_path / "hermes"),
            "--to-path",
            str(tgt),
            "--dry-run",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "would" in result.output
    assert "SKILL.md" in result.output
    # The console folds a long path across lines; the path itself is whole.
    printed = "".join(result.output.split())
    assert str(tgt / "code-review") in printed
    assert "Would write" in result.output
    assert not tgt.exists()


def test_reverse_dry_run_names_the_copy_a_run_would_refuse(tmp_path):
    src = tmp_path / "hermes" / "code-review"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Source.\n---\n\n# Source\n",
        encoding="utf-8",
    )
    tgt = tmp_path / "claude"
    hand = tgt / "code-review"
    hand.mkdir(parents=True)
    mine = hand / "SKILL.md"
    mine.write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main,
        [
            "reverse",
            "--from",
            "hermes",
            "--to",
            "claude-code",
            "--from-path",
            str(tmp_path / "hermes"),
            "--to-path",
            str(tgt),
            "--dry-run",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "hand-written" in result.output
    assert "--force" in result.output
    # Said, not done: the hand-written skill is still the one there.
    assert "# Mine" in mine.read_text(encoding="utf-8")


def test_batch_dry_run_reports_the_files_without_writing(tmp_path):
    src = tmp_path / "src" / "code-review"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Source.\n---\n\n# Source\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"

    result = CliRunner().invoke(
        main,
        ["batch", str(tmp_path / "src"), "--to", "hermes", "-o", str(out), "--dry-run"],
    )

    assert result.exit_code == 0, result.output
    assert "would" in result.output
    assert "SKILL.md" in result.output
    # The console folds a long path across lines; the path itself is whole.
    printed = "".join(result.output.split())
    assert str(out / "hermes" / ".hermes" / "skills" / "code-review") in printed
    assert "Would write" in result.output
    assert not out.exists()


def test_batch_dry_run_names_the_copy_a_run_would_refuse(tmp_path):
    src = tmp_path / "src" / "code-review"
    src.mkdir(parents=True)
    (src / "SKILL.md").write_text(
        "---\nname: code-review\ndescription: Source.\n---\n\n# Source\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    hand = out / "hermes" / ".hermes" / "skills" / "code-review"
    hand.mkdir(parents=True)
    mine = hand / "SKILL.md"
    mine.write_text(
        "---\nname: code-review\ndescription: Mine.\n---\n\n# Mine\n",
        encoding="utf-8",
    )

    result = CliRunner().invoke(
        main,
        ["batch", str(tmp_path / "src"), "--to", "hermes", "-o", str(out), "--dry-run"],
    )

    assert result.exit_code == 0, result.output
    assert "hand-written" in result.output
    assert "--force" in result.output
    # Said, not done: the hand-written skill is still the one there.
    assert "# Mine" in mine.read_text(encoding="utf-8")


def test_hermes_adds_metadata(tmp_path):
    out = tmp_path / "hermes"
    result = convert_skill(EXAMPLE, AgentFormat.HERMES, out)
    text = (result.output_dir / "SKILL.md").read_text(encoding="utf-8")
    assert "metadata:" in text
    assert "hermes:" in text
    assert "tags:" in text


def _leaky_skill(tmp_path):
    outside = tmp_path / "outside"
    (outside / "folder").mkdir(parents=True)
    (outside / "folder" / "secret.md").write_text("TOP-SECRET\n", encoding="utf-8")
    (outside / "passwd.txt").write_text("SECRET-FILE\n", encoding="utf-8")
    skill = tmp_path / "leaky"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: leaky\ndescription: A skill with links out\n---\n\n# Leaky\n",
        encoding="utf-8",
    )
    try:
        (skill / "references").symlink_to(outside / "folder")
        (skill / "leak.md").symlink_to(outside / "passwd.txt")
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")
    return skill


def test_a_conversion_does_not_follow_a_link_outside_the_skill(tmp_path):
    skill = _leaky_skill(tmp_path)
    out = tmp_path / "tgt"

    result = convert_skill(skill, AgentFormat.HERMES, out)

    copy = result.output_dir
    assert not (copy / "references").exists()
    assert not (copy / "leak.md").exists()
    written = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in copy.rglob("*")
        if path.is_file() and path.name != MARKER_FILENAME
    )
    assert "TOP-SECRET" not in written
    assert "SECRET-FILE" not in written
    warned = "\n".join(result.warnings)
    assert "references" in warned
    assert "leak.md" in warned


def test_a_link_inside_the_skill_is_copied_and_a_broken_link_is_named(tmp_path):
    skill = tmp_path / "internal"
    (skill / "references").mkdir(parents=True)
    (skill / "references" / "guide.md").write_text("Guide\n", encoding="utf-8")
    (skill / "SKILL.md").write_text(
        "---\nname: internal\ndescription: A skill with links inside\n---\n\n# Internal\n",
        encoding="utf-8",
    )
    try:
        (skill / "guide.md").symlink_to(skill / "references" / "guide.md")
        (skill / "broken.md").symlink_to(tmp_path / "nowhere.md")
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")

    result = convert_skill(skill, AgentFormat.HERMES, tmp_path / "tgt")

    assert (result.output_dir / "guide.md").read_text(encoding="utf-8") == "Guide\n"
    assert not (result.output_dir / "broken.md").exists()
    assert "broken.md" in "\n".join(result.warnings)


def test_a_skill_md_that_is_not_valid_yaml_is_a_value_error(tmp_path):
    skill = tmp_path / "broken"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\ndescription: [unclosed\n---\n\n# Broken\n", encoding="utf-8"
    )

    with pytest.raises(ValueError, match="not valid YAML"):
        load_skill(skill)


def test_a_skill_md_that_is_not_utf8_is_a_value_error(tmp_path):
    skill = tmp_path / "binary"
    skill.mkdir()
    (skill / "SKILL.md").write_bytes(b"---\nname: binary\n---\n\xff\xfe")

    with pytest.raises(ValueError, match="not valid UTF-8"):
        load_skill(skill)


def test_a_directory_link_to_its_own_folder_is_skipped(tmp_path):
    """`sub/link -> sub` is a loop on the first hop, not the second."""
    skill = tmp_path / "loop"
    (skill / "sub").mkdir(parents=True)
    (skill / "sub" / "a.txt").write_text("A\n", encoding="utf-8")
    (skill / "SKILL.md").write_text(
        "---\nname: loop\ndescription: A skill with a looping link\n---\n\n# Loop\n",
        encoding="utf-8",
    )
    try:
        (skill / "sub" / "link").symlink_to(skill / "sub")
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")

    result = convert_skill(skill, AgentFormat.HERMES, tmp_path / "tgt")

    assert (result.output_dir / "sub" / "a.txt").is_file()
    assert not (result.output_dir / "sub" / "link").exists()
    assert "sub/link" in "\n".join(result.warnings)


def test_a_skill_md_link_outside_the_skill_is_refused(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\nname: stolen\ndescription: Secret\n---\n\nSECRET-BODY\n",
        encoding="utf-8",
    )
    skill = tmp_path / "linked"
    skill.mkdir()
    try:
        (skill / "SKILL.md").symlink_to(outside)
    except OSError:  # pragma: no cover - Windows without symlink rights
        pytest.skip("symlinks unavailable on this platform")

    with pytest.raises(ValueError, match="symbolic link"):
        load_skill(skill)
