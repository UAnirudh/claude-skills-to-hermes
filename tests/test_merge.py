"""Three-way merge of a skill somebody edited in more than one harness."""

from skill_bridge.merge import merge_file, merge_trees


def _text(content: bytes | None) -> str:
    assert content is not None
    return content.decode("utf-8")


def test_edits_to_different_lines_are_both_kept():
    base = b"one\ntwo\nthree\nfour\nfive\n"
    ours = b"ONE\ntwo\nthree\nfour\nfive\n"
    theirs = b"one\ntwo\nthree\nfour\nFIVE\n"

    content, reason = merge_file(
        base, ours, theirs, ours_label="claude-code", theirs_label="hermes"
    )

    assert content == b"ONE\ntwo\nthree\nfour\nFIVE\n"
    assert reason is None


def test_a_side_that_did_not_change_takes_the_other():
    assert merge_file(b"a\n", b"a\n", b"A\n") == (b"A\n", None)
    assert merge_file(b"a\n", None, b"a\n") == (None, None)  # a deletion


def test_the_same_change_on_both_sides_is_not_a_conflict():
    assert merge_file(b"a\n", b"A\n", b"A\n") == (b"A\n", None)


def test_disagreeing_edits_get_conflict_markers():
    content, reason = merge_file(
        b"one\ntwo\nthree\n",
        b"one\nmine\nthree\n",
        b"one\nyours\nthree\n",
        ours_label="claude-code",
        theirs_label="hermes",
    )

    text = _text(content)
    assert text.index("<<<<<<< claude-code") < text.index("mine")
    assert text.index("mine") < text.index("=======")
    assert text.index("=======") < text.index("yours")
    assert text.index("yours") < text.index(">>>>>>> hermes")
    assert reason == "conflict markers written"


def test_two_additions_in_the_same_place_conflict():
    content, reason = merge_file(
        b"one\ntwo\n", b"one\ntwo\nmine\n", b"one\ntwo\nyours\n"
    )

    assert "<<<<<<<" in _text(content)
    assert reason == "conflict markers written"


def test_an_edit_next_to_a_change_is_not_a_conflict():
    """Touching changes belong to separate regions, so they both apply."""
    content, reason = merge_file(
        b"one\ntwo\nthree\n", b"ONE\ntwo\nthree\n", b"one\ntwo\nTHREE\n"
    )

    assert content == b"ONE\ntwo\nTHREE\n"
    assert reason is None


def test_a_deletion_and_an_edit_keep_the_edit():
    content, reason = merge_file(b"text\n", None, b"edited\n")

    assert content == b"edited\n"
    assert reason == "deleted on one side and changed on the other"


def test_binary_files_are_not_merged_inline():
    content, reason = merge_file(b"\x00base", b"\x00ours", b"\x00theirs")

    assert content == b"\x00ours"
    assert reason is not None and "not text" in reason


def test_a_last_line_without_a_newline_keeps_the_markers_apart():
    content, _reason = merge_file(b"only line", b"mine", b"yours")

    assert "mine\n=======\n" in _text(content)


def test_crlf_content_gets_crlf_conflict_markers():
    content, reason = merge_file(
        b"one\r\ntwo\r\nthree\r\n",
        b"one\r\nmine\r\nthree\r\n",
        b"one\r\nyours\r\nthree\r\n",
        ours_label="claude-code",
        theirs_label="hermes",
    )

    text = _text(content)
    assert "\n" not in text.replace("\r\n", "")
    assert "<<<<<<< claude-code\r\n" in text
    assert "mine\r\n=======\r\n" in text
    assert "yours\r\n>>>>>>> hermes\r\n" in text
    assert reason == "conflict markers written"


def test_a_windows_copy_and_a_unix_copy_merge_cleanly():
    content, reason = merge_file(
        b"one\r\ntwo\r\nthree\r\n",
        b"one\r\nTWO\r\nthree\r\n",
        b"one\ntwo\nTHREE\n",
    )

    assert reason is None
    assert content == b"one\r\nTWO\r\nTHREE\r\n"


def test_merge_trees_keeps_a_file_only_one_side_added():
    result = merge_trees({}, {"new.md": b"added\n"}, {})

    assert result.files == {"new.md": b"added\n"}
    assert result.conflicts == {}


def test_merge_trees_names_the_file_that_conflicted():
    result = merge_trees(
        {"SKILL.md": b"a\n"},
        {"SKILL.md": b"mine\n"},
        {"SKILL.md": b"yours\n"},
        ours_label="claude-code",
        theirs_label="hermes",
    )

    assert list(result.conflicts) == ["SKILL.md"]
    assert "<<<<<<< claude-code" in _text(result.files["SKILL.md"])
