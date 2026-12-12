"""Removing a date from an entry also removes its wrapper and separator."""

import pytest

from orchestrator.core.changelog import entry_line, write_entry


@pytest.mark.parametrize(
    "reply, expected",
    [
        ("- [2026-12-13] Add X", "- Add X"),
        ("* 2026-12-13: Add X", "- Add X"),
        ("2026-12-13: Added X", "- Added X"),
        ("- 2026-12-13 - Added X", "- Added X"),
        ("- **2026-12-13** — Added X", "- Added X"),
        ("- (2026-12-13) Added X", "- Added X"),
        ("**[2026-12-13]** Added X", "- Added X"),
        ("- Added X (2026-12-13)", "- Added X"),
        ("- [2026-12-13 10:00] Added X", "- Added X"),
    ],
)
def test_entry_line_drops_date_wrappers_and_separators(reply, expected):
    assert entry_line(reply) == expected


def test_entry_line_skips_a_line_that_was_only_a_wrapped_date():
    assert entry_line("- (2026-12-13)") == ""
    assert entry_line("- [2026-12-13]\n- Added X") == "- Added X"


@pytest.mark.parametrize(
    "reply, expected",
    [
        ("[auth] Fixed login redirect.", "- [auth] Fixed login redirect."),
        ("- Added X (#12)", "- Added X (#12)"),
        ("- **Fixed** redirect loop.", "- **Fixed** redirect loop."),
        ("- — keep dash", "- — keep dash"),
    ],
)
def test_entry_line_keeps_wrappers_and_dashes_without_a_date(reply, expected):
    assert entry_line(reply) == expected


def test_write_entry_writes_no_date_residue(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text("## [Unreleased]\n", encoding="utf-8")
    assert write_entry(path, "- 2026-12-13: Added X")
    assert path.read_text(encoding="utf-8") == "## [Unreleased]\n\n- Added X\n"
