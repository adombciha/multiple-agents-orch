"""Edge cases for removing a dated wrapper or separator from a CHANGELOG entry."""

import pytest

from orchestrator.core.changelog import entry_line, write_entry


@pytest.mark.parametrize(
    "reply, expected",
    [
        ("+ 2026-12-13 – Added X", "- Added X"),
        ("1. 2026-12-13: Added X", "- Added X"),
        ("- (2026-12-13T10:00:00) Added X", "- Added X"),
        ("- **2026-12-13 10:00** :: Added X", "- Added X"),
        ("- [2026-12-13] [2026-12-14] Added X", "- Added X"),
        ("- Added X [2026-12-13]", "- Added X"),
        ("- Added X **2026-12-13**", "- Added X"),
    ],
)
def test_entry_line_drops_other_date_wrappers_and_separators(reply, expected):
    assert entry_line(reply) == expected


def test_entry_line_keeps_real_bold_and_code_around_a_removed_date():
    assert entry_line("- **Fixed** on 2026-12-13 the `a` `b` call") == (
        "- **Fixed** on the `a` `b` call"
    )


def test_entry_line_keeps_a_non_date_paren_next_to_a_removed_date():
    assert entry_line("- 2026-12-13: Added X (#12)") == "- Added X (#12)"


@pytest.mark.parametrize(
    "reply", ["- **2026-12-13**", "2026-12-13:", "* [2026-12-13 10:00] —"]
)
def test_entry_line_returns_nothing_for_a_date_only_reply(reply):
    assert entry_line(reply) == ""


def test_write_entry_skips_a_date_only_line_and_writes_the_next(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text("## [Unreleased]\n", encoding="utf-8")
    assert write_entry(path, "- **2026-12-13** —\n- (2026-12-13) Fixed Y")
    text = path.read_text(encoding="utf-8")
    assert "- Fixed Y\n" in text
    for residue in ("[]", "()", "****", "- —", "- :"):
        assert residue not in text
