from __future__ import annotations

from orchestrator.core.changelog import write_entry


def test_write_entry_keeps_entry_that_is_prefix_of_existing_line(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(
        "## [Unreleased]\n\n### Fixed\n\n- Fix login bug in auth module\n",
        encoding="utf-8",
    )

    assert write_entry(path, "- Fix login bug") is True
    text = path.read_text(encoding="utf-8")
    assert "- Fix login bug\n" in text
    assert "- Fix login bug in auth module" in text


def test_write_entry_keeps_entry_that_is_substring_of_existing_line(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text(
        "## [Unreleased]\n\n### Changed\n\n- Add tests for parser\n",
        encoding="utf-8",
    )

    assert write_entry(path, "Add tests") is True
    lines = path.read_text(encoding="utf-8").splitlines()
    assert "- Add tests" in lines
    assert "- Add tests for parser" in lines


def test_write_entry_skips_exact_duplicate_line(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    original = "## [Unreleased]\n\n### Fixed\n\n- Fix login bug\n"
    path.write_text(original, encoding="utf-8")

    assert write_entry(path, "- Fix login bug") is False
    assert path.read_text(encoding="utf-8") == original


def test_write_entry_skips_line_already_written_with_run_marker(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    original = (
        "## [Unreleased]\n\n### Fixed\n\n- Fixed x. <!-- ai-company-run: abc -->\n"
    )
    path.write_text(original, encoding="utf-8")

    assert write_entry(path, "- Fixed x.") is False
    assert path.read_text(encoding="utf-8") == original


def test_write_entry_logs_when_skipping_duplicate(tmp_path, capsys):
    path = tmp_path / "CHANGELOG.md"
    marker = "<!-- ai-company-run: abc -->"
    path.write_text(
        f"## [Unreleased]\n\n### Fixed\n\n- Fixed x. {marker}\n",
        encoding="utf-8",
    )

    assert write_entry(path, "- Fixed x.") is False
    assert (
        "CHANGELOG.md already has this entry; not written again."
        in capsys.readouterr().out
    )

    assert write_entry(path, "- Fixed y.", marker) is False
    assert (
        "CHANGELOG.md already has this entry; not written again."
        in capsys.readouterr().out
    )
