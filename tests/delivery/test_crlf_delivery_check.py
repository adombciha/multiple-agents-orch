"""A CRLF file kept by the Developer passes the delivery whitespace check."""

from unittest.mock import Mock

import pytest

from orchestrator.core.errors import DeliveryRepairQueued
from orchestrator.core.state import AgentOrchestrator
from tests.workflow.test_workflow_e2e import git

EDIT = "[FILE_EDIT_START: answer.py]\n[OLD]\nANSWER = 1\n[NEW]\n{new}\n[FILE_EDIT_END: answer.py]"


@pytest.fixture
def crlf_delivery_app(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\nbrain.db*\n")
    (tmp_path / "answer.py").write_bytes(b"A = 1\r\nANSWER = 1\r\nB = 2\r\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "baseline")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    git(
        tmp_path,
        "worktree",
        "add",
        "-b",
        "ai-feature-branch",
        str(app.ai_dir / "worktree"),
    )
    app.request_path.write_text("Only modify answer.py")
    app.requirements_path.write_text("Only modify answer.py")
    app.state.update(
        state="WAITING_FOR_DELIVERY",
        delivery_artifacts_prepared=True,
        changelog_written=True,
        tasks=[{"id": "T1", "target_files": ["answer.py"], "status": "completed"}],
    )
    app.save_state()
    return app


def test_one_line_edit_to_crlf_file_passes_delivery_check(crlf_delivery_app):
    app = crlf_delivery_app
    app.developer.parse_and_write_files(EDIT.format(new="ANSWER = 2"), ["answer.py"])

    app.create_delivery_preview()

    assert "1 insertion(+), 1 deletion(-)" in app.state["delivery_preview"]["diff_stat"]


def test_trailing_spaces_in_crlf_file_still_queue_repair(crlf_delivery_app):
    app = crlf_delivery_app
    app.developer.parse_and_write_files(EDIT.format(new="ANSWER = 2  "), ["answer.py"])

    with pytest.raises(DeliveryRepairQueued):
        app.create_delivery_preview()

    assert "trailing whitespace" in app.state["tasks"][-1]["description"]


def test_repository_whitespace_rules_still_apply(crlf_delivery_app):
    """The owner's core.whitespace is kept, not replaced: here it allows trailing spaces."""
    app = crlf_delivery_app
    git(app.workspace, "config", "core.whitespace", "-blank-at-eol")
    app.developer.parse_and_write_files(EDIT.format(new="ANSWER = 2  "), ["answer.py"])

    app.create_delivery_preview()

    assert app.state["delivery_preview"]
