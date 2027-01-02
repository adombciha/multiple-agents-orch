"""CRLF CHANGELOG.md through the manager and delivery flows."""

from __future__ import annotations

import pytest

from orchestrator.core.changelog import write_entry
from tests.delivery.test_changelog_line_placement import _prepare_manager
from tests.delivery.test_crlf_delivery_check import (
    crlf_delivery_app,  # noqa: F401  (fixture)
)
from tests.workflow.test_workflow_e2e import git

EXISTING = b"## [Unreleased]\r\n\r\n### Fixed\r\n\r\n- old fix\r\n"
MARKER = "<!-- ai-company-run: run-1 -->"


def test_completed_step_adds_one_crlf_line(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    path = _prepare_manager(app, monkeypatch, "- Fixed login redirect.\r\n", "")
    path.write_bytes(EXISTING)

    app.manager.step_completed()

    entry = f"- Fixed login redirect. {MARKER}\r\n".encode()
    assert path.read_bytes() == EXISTING.replace(b"- old", entry + b"- old")


@pytest.mark.parametrize(
    "existing",
    [b"# Changelog\r\n\r\n- old\r\n", b"# Changelog\r\n\r\n- old"],
    ids=["trailing-newline", "no-trailing-newline"],
)
def test_entry_appended_without_unreleased_section_keeps_crlf(tmp_path, existing):
    path = tmp_path / "CHANGELOG.md"
    path.write_bytes(existing)

    assert write_entry(path, "- Fixed x.") is True

    raw = path.read_bytes()
    assert raw.startswith(existing)
    assert raw.endswith(b"- Fixed x.\r\n")
    assert raw.count(b"\r\n") == raw.count(b"\n")
    assert b"\r\r" not in raw


def test_delivery_diff_of_crlf_changelog_is_one_line(crlf_delivery_app):  # noqa: F811
    app = crlf_delivery_app
    worktree = app.ai_dir / "worktree"
    path = worktree / "CHANGELOG.md"
    path.write_bytes(EXISTING)
    git(worktree, "add", "CHANGELOG.md")
    git(worktree, "commit", "-m", "add changelog")
    git(app.workspace, "merge", "--ff-only", "ai-feature-branch")

    assert write_entry(path, "- Fixed x.", MARKER) is True
    app.create_delivery_preview()

    stat = app.state["delivery_preview"]["diff_stat"]
    assert "1 file changed, 1 insertion(+)" in stat
    assert "deletion" not in stat
