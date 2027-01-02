"""Extra delivery checks for the company-memory database filter."""

import pytest

from orchestrator.core.state import AgentOrchestrator
from orchestrator.delivery import delivery
from tests.workflow.test_workflow_e2e import git


@pytest.mark.parametrize("name", ["brain.db-shm", "brain.db-wal", "brain.db-journal"])
def test_workspace_changes_ignores_brain_db_sidecars_but_not_lookalikes(tmp_path, name):
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\n", encoding="utf-8")
    git(tmp_path, "add", ".gitignore")
    git(tmp_path, "commit", "-m", "baseline")

    app = AgentOrchestrator(tmp_path)
    (tmp_path / name).write_bytes(b"x")
    (tmp_path / "brain.db.bak").write_bytes(b"x")

    assert delivery._workspace_changes(app) == ["?? brain.db.bak"]
