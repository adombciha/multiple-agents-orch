"""Delivery ignores the orchestrator's own company-memory database."""

import pytest

from orchestrator.core.state import AgentOrchestrator
from orchestrator.delivery import delivery
from tests.workflow.test_orchestrator import _git_delivery_workspace
from tests.workflow.test_workflow_e2e import git


@pytest.mark.parametrize(
    "dirty_path",
    ["brain.db", "brain.db-journal", "brain.db-wal"],
)
def test_delivery_ignores_company_memory_database(tmp_path, monkeypatch, dirty_path):
    app, _ = _git_delivery_workspace(
        tmp_path / "repo",
        monkeypatch,
        dirty_workspace=True,
        dirty_path=dirty_path,
    )

    assert delivery._workspace_changes(app) == []


def test_delivery_still_blocks_owner_file_named_like_brain_db_in_subdirectory(
    tmp_path, monkeypatch
):
    app, _ = _git_delivery_workspace(
        tmp_path / "repo",
        monkeypatch,
        dirty_workspace=True,
        dirty_path="sub/brain.db",
    )

    assert delivery._workspace_changes(app) == [" M sub/brain.db"]


def test_delivery_ignores_configured_brain_db_path(tmp_path, monkeypatch):
    app, _ = _git_delivery_workspace(
        tmp_path / "repo",
        monkeypatch,
        dirty_workspace=True,
        dirty_path="data/memory.db-wal",
    )
    app.config["brain_db"] = "data/memory.db"

    assert delivery._workspace_changes(app) == []


def test_workspace_changes_ignores_untracked_brain_db_in_real_repo(tmp_path):
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\n", encoding="utf-8")
    git(tmp_path, "add", ".gitignore")
    git(tmp_path, "commit", "-m", "baseline")

    app = AgentOrchestrator(tmp_path)
    (tmp_path / "brain.db").write_bytes(b"sqlite")
    (tmp_path / "owner.txt").write_text("owner change\n", encoding="utf-8")

    assert delivery._workspace_changes(app) == ["?? owner.txt"]
