from __future__ import annotations

from unittest.mock import Mock

import pytest

from orchestrator.core.changelog import entry_line, insert_entry, write_entry

REPLY_71 = (
    "**CHANGELOG Entry**\n"
    "```markdown\n"
    "- **committer**: you\n"
    "- **date**: `2024-03-20`\n"
    "- Fixed login redirect in `app.py`.\n"
    "```\n"
)
LINE_71 = "- Fixed login redirect in `app.py`."


def test_entry_line_drops_fence_heading_and_fabricated_metadata():
    line = entry_line(REPLY_71)

    assert line == LINE_71
    assert "\n" not in line
    for noise in ("```", "committer", "2024-03-20"):
        assert noise not in line


def test_entry_line_strips_log_timestamp_prefix():
    reply = "[2023-08-29 16:45:00 - 2023-08-29 17:15:00] INFO - Added retry to fetch()."

    line = entry_line(reply)

    assert line == "- Added retry to fetch()."
    assert "2023-08-29" not in line


def test_entry_line_keeps_links_and_handles_crlf():
    reply = "## Title\r\n\r\n* Fixed [docs](https://x.y/z) and `a.b`.\r\n- second\r\n"

    assert entry_line(reply) == "- Fixed [docs](https://x.y/z) and `a.b`."


def test_entry_line_empty_when_nothing_left():
    assert entry_line("") == ""
    assert entry_line("## Heading\n```\n```\n") == ""
    assert entry_line("- **date**: 2024-01-01") == ""


EXISTING = (
    "# Changelog\n\n## [Unreleased]\n\n### Changed\n\n- old change\n\n"
    "### Fixed\n\n- old fix\n\n## [0.1.0]\n\n- ancient\n"
)


def test_insert_goes_under_unreleased_fixed():
    result = insert_entry(EXISTING, "- Fixed x.")

    assert result == EXISTING.replace("### Fixed\n\n", "### Fixed\n\n- Fixed x.\n", 1)
    assert (
        result.index("### Fixed")
        < result.index("- Fixed x.")
        < result.index("- old fix")
    )
    assert result.index("- Fixed x.") < result.index("## [0.1.0]")


def test_insert_non_fix_goes_under_changed():
    result = insert_entry(EXISTING, "- Added x.")

    assert (
        result.index("### Changed")
        < result.index("- Added x.")
        < result.index("- old change")
    )


def test_insert_ignores_fixed_outside_unreleased():
    existing = "## [Unreleased]\n\n- a\n\n## [0.1.0]\n\n### Fixed\n\n- b\n"

    result = insert_entry(existing, "- Fixed x.")

    assert (
        result
        == "## [Unreleased]\n\n- Fixed x.\n- a\n\n## [0.1.0]\n\n### Fixed\n\n- b\n"
    )


def test_insert_without_unreleased_appends():
    assert insert_entry("# Changelog\n\n- a\n", "- Fixed x.") == (
        "# Changelog\n\n- a\n\n\n- Fixed x.\n"
    )
    assert insert_entry("", "- Fixed x.") == "- Fixed x.\n"


def test_insert_under_unreleased_without_subsections():
    assert insert_entry("## [Unreleased]\n\n- a\n", "- Fixed x.") == (
        "## [Unreleased]\n\n- Fixed x.\n- a\n"
    )


def test_insert_when_unreleased_is_last_line():
    assert insert_entry("## [Unreleased]\n", "- Fixed x.") == (
        "## [Unreleased]\n\n- Fixed x.\n"
    )


def test_insert_before_directly_following_heading():
    result = insert_entry("## [Unreleased]\n### Fixed\n## [0.1.0]\n", "- Fixed x.")

    assert result == "## [Unreleased]\n### Fixed\n\n- Fixed x.\n\n## [0.1.0]\n"


def _prepare_manager(app, monkeypatch, reply, existing):
    app.has_git = False
    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.state["run_id"] = "run-1"
    path = app.workspace / "CHANGELOG.md"
    path.write_text(existing, encoding="utf-8")
    monkeypatch.setattr(app.manager, "call_manager", Mock(return_value="summary"))
    monkeypatch.setattr(
        app.assistant, "generate_meeting_memory", Mock(return_value="memory")
    )
    monkeypatch.setattr(app.assistant, "generate_changelog", Mock(return_value=reply))
    return path


def test_manager_writes_single_line_under_fixed(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    existing = "## [Unreleased]\n\n### Fixed\n\n- old fix\n"
    path = _prepare_manager(app, monkeypatch, REPLY_71, existing)

    app.manager.step_completed()

    text = path.read_text(encoding="utf-8")
    assert "### Fixed\n\n- Fixed login redirect in `app.py`." in text
    assert text.index("- Fixed login") < text.index("- old fix")
    for noise in ("```", "committer", "2024-03-20", "CHANGELOG Entry"):
        assert noise not in text
    assert write_entry(path, REPLY_71) is False
    assert text.count("Fixed login redirect") == 1


def test_manager_skips_empty_entry_with_warning(
    initialized_orchestrator, monkeypatch, capsys
):
    app = initialized_orchestrator
    existing = "## [Unreleased]\n\n- a\n"
    path = _prepare_manager(app, monkeypatch, "**Entry**\n```\n```", existing)

    app.manager.step_completed()

    assert path.read_text(encoding="utf-8") == existing
    assert "no usable entry" in capsys.readouterr().out


def test_write_entry_marker_keeps_one_line_and_is_idempotent(tmp_path):
    path = tmp_path / "CHANGELOG.md"
    path.write_text("## [Unreleased]\n", encoding="utf-8")
    marker = "<!-- ai-company-run: r -->"

    assert write_entry(path, "- Fixed x.", marker) is True
    assert write_entry(path, "- Fixed y.", marker) is False
    assert (
        path.read_text(encoding="utf-8") == f"## [Unreleased]\n\n- Fixed x. {marker}\n"
    )


def test_entry_line_skips_bulleted_date_only_line():
    assert entry_line("- 2024-03-20") == ""
    assert (
        entry_line("- 2024-03-20 12:30:00\n- Fixed login redirect.")
        == "- Fixed login redirect."
    )
    assert entry_line("1. 2024-03-20\n2. Added retry.") == "- Added retry."


def test_entry_line_skips_table_rows_and_metadata_variants():
    reply = (
        "**Summary**:\n"
        "| Field | Value |\n"
        "| --- | --- |\n"
        "- **time**: 12:00\n"
        "* Author: bot\n"
        "+ version: 1.2.3\n"
        "1. **Fixed** redirect loop.\n"
    )

    assert entry_line(reply) == "- **Fixed** redirect loop."
    assert entry_line("2) Added fallback.\n") == "- Added fallback."
    assert entry_line("+ Added plus bullet.\n") == "- Added plus bullet."


def test_entry_line_preserves_non_date_brackets_and_strips_inline_timestamps():
    assert (
        entry_line("[auth] Fixed login redirect.") == "- [auth] Fixed login redirect."
    )
    assert (
        entry_line("WARNING: Fixed timeout 2024-03-20 14:30:00 in client.py.")
        == "- Fixed timeout in client.py."
    )


def test_insert_falls_back_to_other_subsection_under_unreleased():
    only_changed = "## [Unreleased]\n\n### Changed\n\n- old\n\n## [0.1.0]\n\n- v0\n"
    res_fix = insert_entry(only_changed, "- Fixed x.")
    assert (
        res_fix.index("### Changed")
        < res_fix.index("- Fixed x.")
        < res_fix.index("- old")
    )

    only_fixed = "## unreleased\n\n### Fixed\n\n- old\n\n## [0.1.0]\n\n- v0\n"
    res_add = insert_entry(only_fixed, "- Added x.")
    assert (
        res_add.index("### Fixed")
        < res_add.index("- Added x.")
        < res_add.index("- old")
    )


def test_write_entry_creates_missing_file_and_skips_creation_when_empty(
    tmp_path, capsys
):
    path = tmp_path / "CHANGELOG.md"

    assert write_entry(path, "```\n```") is False
    assert not path.exists()
    assert "no usable entry" in capsys.readouterr().out

    assert write_entry(path, "1. Added feature.") is True
    assert path.read_text(encoding="utf-8") == "- Added feature.\n"


def test_write_entry_propagates_write_errors(tmp_path):
    directory = tmp_path / "CHANGELOG.md"
    directory.mkdir()

    with pytest.raises(OSError):
        write_entry(directory, "- Fixed x.")


def test_manager_step_completed_second_run_keeps_single_entry_with_marker(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    existing = "## [Unreleased]\n\n### Fixed\n\n- old fix\n"
    path = _prepare_manager(app, monkeypatch, REPLY_71, existing)

    app.manager.step_completed()
    first = path.read_text(encoding="utf-8")
    assert "<!-- ai-company-run: run-1 -->" in first
    entry_lines = [ln for ln in first.splitlines() if "Fixed login redirect" in ln]
    assert len(entry_lines) == 1
    assert "<!-- ai-company-run: run-1 -->" in entry_lines[0]

    app.state.setdefault("delivery", {})["report_done"] = False
    monkeypatch.setattr(
        app.assistant, "generate_changelog", Mock(return_value="- Fixed another bug.")
    )
    app.manager.step_completed()

    assert path.read_text(encoding="utf-8") == first


def test_code_span_wrapped_log_line_and_model_link_are_dropped():
    # Real reply from the replay experiment (task #72, deepseek-r1:7b)
    reply = (
        "`[2023-08-29 16:45:00 - 2023-08-29 17:15:00] INFO - Modified `escalate_developer_backend` "
        "to avoid unnecessary Ollama model exploration. <https://github.com/your-repository>: "
        "Backends, State, and Tests`"
    )
    assert entry_line(reply) == (
        "- Modified `escalate_developer_backend` to avoid unnecessary Ollama model exploration."
    )


def test_meta_label_is_dropped_but_inline_code_kept():
    reply = "**Summary:** The task `escalate_developer_backend` has been repaired."
    assert entry_line(reply) == (
        "- The task `escalate_developer_backend` has been repaired."
    )
    assert entry_line("`a.py` and `b.py` now close files.") == (
        "- `a.py` and `b.py` now close files."
    )
