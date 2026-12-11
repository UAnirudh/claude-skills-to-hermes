"""Rules that ``validate_skill`` applies to a canonical bundle."""

from pathlib import Path

import pytest

from skill_bridge.models import SkillBundle
from skill_bridge.validator import ValidationIssue, ValidationReport, validate_skill


def make_bundle(tmp_path: Path, *, dir_name: str = "sample-skill", **overrides):
    """A bundle that passes every rule, with single fields swapped out."""
    root = tmp_path / dir_name
    root.mkdir(parents=True, exist_ok=True)
    fields = {
        "root": root,
        "name": "sample-skill",
        "description": "Review code for bugs and style problems.",
        "body": "# Sample Skill\n\nDo the work.\n",
        "frontmatter": {},
    }
    fields.update(overrides)
    return SkillBundle(**fields)


def issues_for(report: ValidationReport, level: str) -> list[ValidationIssue]:
    return [i for i in report.issues if i.level == level]


def test_a_valid_bundle_has_no_issues(tmp_path):
    report = validate_skill(make_bundle(tmp_path))

    assert report.ok
    assert report.skill_name == "sample-skill"
    assert report.issues == []


def test_errors_and_warnings_are_reported_separately():
    report = ValidationReport(skill_name="sample-skill")
    report.issues.extend(
        [
            ValidationIssue("error", "name", "name is required"),
            ValidationIssue("warning", "body", "body is long"),
        ]
    )

    assert not report.ok
    assert [i.message for i in report.errors()] == ["name is required"]
    assert [i.message for i in report.warnings()] == ["body is long"]


def test_a_warning_alone_keeps_the_report_ok(tmp_path):
    report = validate_skill(make_bundle(tmp_path, description="Too short."))

    assert report.ok
    assert report.errors() == []
    assert [i.field for i in report.warnings()] == ["description"]


def test_a_missing_name_is_an_error(tmp_path):
    report = validate_skill(make_bundle(tmp_path, name=""))

    assert not report.ok
    assert [(i.field, i.message) for i in report.errors()] == [
        ("name", "name is required")
    ]


def test_a_name_longer_than_64_characters_is_an_error(tmp_path):
    report = validate_skill(make_bundle(tmp_path, name="a" * 65))

    assert not report.ok
    assert [i.message for i in report.errors()] == [
        "name must be at most 64 characters"
    ]


def test_a_name_of_exactly_64_characters_is_accepted(tmp_path):
    report = validate_skill(make_bundle(tmp_path, name="a" * 64))

    assert report.ok


@pytest.mark.parametrize(
    "name",
    ["Bad-Name", "-leading", "trailing-", "double--hyphen", "under_score"],
    ids=repr,
)
def test_a_name_that_breaks_the_pattern_is_an_error(tmp_path, name):
    report = validate_skill(make_bundle(tmp_path, name=name))

    expected = (
        "name must be lowercase alphanumeric with single hyphens "
        "(no leading/trailing hyphen)"
    )

    assert not report.ok
    assert [i.message for i in report.errors()] == [expected]


def test_a_directory_name_that_differs_is_a_warning(tmp_path):
    report = validate_skill(make_bundle(tmp_path, dir_name="other-dir"))

    assert report.ok
    assert [i.message for i in report.warnings()] == [
        "directory name 'other-dir' should match skill name 'sample-skill'"
    ]


def test_a_matching_directory_name_adds_no_warning(tmp_path):
    report = validate_skill(make_bundle(tmp_path, dir_name="sample-skill"))

    assert report.warnings() == []


def test_strict_dir_name_off_skips_the_directory_check(tmp_path):
    report = validate_skill(
        make_bundle(tmp_path, dir_name="other-dir"), strict_dir_name=False
    )

    assert report.issues == []


def test_a_missing_description_is_an_error(tmp_path):
    report = validate_skill(make_bundle(tmp_path, description=""))

    assert not report.ok
    assert [(i.field, i.message) for i in report.errors()] == [
        ("description", "description is required")
    ]


def test_a_description_longer_than_1024_characters_is_an_error(tmp_path):
    report = validate_skill(make_bundle(tmp_path, description="d" * 1025))

    assert not report.ok
    assert [i.message for i in report.errors()] == [
        "description must be at most 1024 characters"
    ]


def test_a_description_of_exactly_1024_characters_is_accepted(tmp_path):
    report = validate_skill(make_bundle(tmp_path, description="d" * 1024))

    assert report.ok
    assert report.issues == []


def test_a_short_description_is_a_warning(tmp_path):
    report = validate_skill(make_bundle(tmp_path, description="d" * 19))

    assert report.ok
    assert [i.message for i in report.warnings()] == [
        "description is very short; include WHAT and WHEN trigger terms"
    ]


def test_a_description_of_exactly_20_characters_is_accepted(tmp_path):
    report = validate_skill(make_bundle(tmp_path, description="d" * 20))

    assert report.issues == []


def test_a_body_longer_than_500_lines_is_a_warning(tmp_path):
    body = "\n".join(["line"] * 501)

    report = validate_skill(make_bundle(tmp_path, body=body))

    assert report.ok
    assert [i.message for i in report.warnings()] == [
        "SKILL.md body is 501 lines; consider splitting into references/"
    ]


def test_a_body_of_exactly_500_lines_is_accepted(tmp_path):
    body = "\n".join(["line"] * 500)

    report = validate_skill(make_bundle(tmp_path, body=body))

    assert report.issues == []


def test_a_compatibility_longer_than_500_characters_is_an_error(tmp_path):
    bundle = make_bundle(tmp_path, frontmatter={"compatibility": "c" * 501})

    report = validate_skill(bundle)

    assert not report.ok
    assert [i.message for i in report.errors()] == [
        "compatibility must be at most 500 characters"
    ]


def test_a_compatibility_of_500_characters_is_accepted(tmp_path):
    bundle = make_bundle(tmp_path, frontmatter={"compatibility": "c" * 500})

    report = validate_skill(bundle)

    assert report.issues == []


def test_a_compatibility_that_is_not_text_is_measured_as_text(tmp_path):
    """A YAML list arrives as a Python list; its ``str`` form is what counts."""
    bundle = make_bundle(tmp_path, frontmatter={"compatibility": ["x"] * 501})

    report = validate_skill(bundle)

    assert not report.ok
    assert [i.field for i in report.errors()] == ["compatibility"]
