"""Sanitization tests for AssistantAgent.generate_changelog (issue #81)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock


def _generate(app, monkeypatch, reply: str) -> str:
    monkeypatch.setattr(app, "call_agent", Mock(return_value=reply))
    return app.assistant.generate_changelog("summary", "diff")


def test_changelog_rewrites_worktree_file_links_to_repo_relative_paths(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    reply = (
        "## Fix paths\n"
        f"- Updated [x.py](file://{app.ai_dir}/worktree/orchestrator/x.py) "
        f"and {app.workspace}/README.md.\n"
    )
    result = _generate(app, monkeypatch, reply)
    assert "(orchestrator/x.py)" in result
    assert "README.md" in result
    assert "file://" not in result
    assert str(app.workspace) not in result
    assert str(app.ai_dir) not in result
    assert str(Path.home()) not in result


def test_changelog_drops_report_tables_and_extra_sections(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    reply = (
        "## Fix foo\n"
        "- Fixed foo in `a.py`.\n\n"
        "## Verification\n"
        "All passed.\n\n"
        "## LiteLLM Token Usage\n"
        "| model | calls |\n"
        "|---|---|\n"
        "| m | 1 |\n"
    )
    result = _generate(app, monkeypatch, reply)
    assert result == "## Fix foo\n- Fixed foo in `a.py`."
    assert "Verification" not in result
    assert "|" not in result
    assert "Token Usage" not in result


def test_changelog_keeps_a_single_heading_entry_unchanged(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    reply = "## Offline smoke delivery\nAdded and verified smoke.py."
    result = _generate(app, monkeypatch, reply)
    assert result == reply


def test_changelog_cuts_table_even_without_heading(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    reply = "- Added x\n| a | b |\n|---|---|"
    result = _generate(app, monkeypatch, reply)
    assert result == "- Added x"


def test_changelog_caps_line_count(initialized_orchestrator, monkeypatch):
    from orchestrator.roles.assistant import MAX_CHANGELOG_LINES

    app = initialized_orchestrator
    reply = "\n".join(f"- item {i}" for i in range(200))
    result = _generate(app, monkeypatch, reply)
    assert len(result.splitlines()) <= MAX_CHANGELOG_LINES


def test_changelog_home_path_outside_workspace_is_masked(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    reply = f"- See file://{Path.home()}/other/y.py for details."
    result = _generate(app, monkeypatch, reply)
    assert str(Path.home()) not in result
    assert "file://" not in result
    assert "~/other/y.py" in result


def test_changelog_allows_h3_subsections_and_crlf(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    reply = "## Release\r\n### Added\r\n- Item A\r\n### Fixed\r\n- Bug B\r\n"
    result = _generate(app, monkeypatch, reply)
    assert result == "## Release\n### Added\n- Item A\n### Fixed\n- Bug B"


def test_changelog_empty_reply_stays_empty(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    assert _generate(app, monkeypatch, "   \r\n  ") == ""


def test_relativize_paths_handles_regex_metacharacters():
    from orchestrator.roles.assistant import _relativize_paths

    root = Path("/tmp/ws+[1](test)")
    text = f"Changed [a.py](file://{root}/pkg/a.py) and {root}/b.py"
    result = _relativize_paths(text, [root])
    assert result == "Changed [a.py](pkg/a.py) and b.py"
