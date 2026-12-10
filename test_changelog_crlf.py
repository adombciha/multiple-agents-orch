"""Writing a delivery CHANGELOG entry must keep CRLF line endings."""

from __future__ import annotations

from orchestrator.core.changelog import write_entry

CRLF_CHANGELOG = (
    b"# Changelog\r\n\r\n"
    b"## [Unreleased]\r\n\r\n"
    b"### Fixed\r\n\r\n"
    b"- old fix\r\n\r\n"
    b"## [1.0.0]\r\n\r\n"
    b"- first\r\n"
)
MARKER = "<!-- ai-company-run: abc -->"


def test_write_entry_keeps_crlf_changelog(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_bytes(CRLF_CHANGELOG)

    changed = write_entry(path, "- Fixed crash on empty input.", MARKER)

    assert changed is True
    raw = path.read_bytes()
    assert b"\n" in raw
    assert raw.count(b"\r\n") == raw.count(b"\n")
    assert b"- Fixed crash on empty input. <!-- ai-company-run: abc -->\r\n" in raw
    assert b"# Changelog\r\n" in raw
    assert b"## [Unreleased]\r\n" in raw
    assert b"### Fixed\r\n" in raw
    assert b"- old fix\r\n" in raw
    assert b"## [1.0.0]\r\n" in raw
    assert b"- first\r\n" in raw


def test_write_entry_keeps_lf_changelog_unchanged_style(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_bytes(CRLF_CHANGELOG.replace(b"\r\n", b"\n"))

    changed = write_entry(path, "- Fixed crash on empty input.", MARKER)

    assert changed is True
    raw = path.read_bytes()
    assert b"\r" not in raw
    assert b"- Fixed crash on empty input. <!-- ai-company-run: abc -->\n" in raw


def test_write_entry_crlf_idempotent_with_marker(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_bytes(CRLF_CHANGELOG)

    assert write_entry(path, "- Fixed crash on empty input.", MARKER) is True
    after_first = path.read_bytes()

    assert write_entry(path, "- Fixed crash on empty input.", MARKER) is False
    assert path.read_bytes() == after_first


def test_write_entry_mixed_endings_written_as_lf(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_bytes(b"## [Unreleased]\r\n- old\n")

    changed = write_entry(path, "- Fixed crash on empty input.", MARKER)

    assert changed is True
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    assert b"- Fixed crash on empty input. <!-- ai-company-run: abc -->\n" in raw
