"""The orchestrator's own company-memory DB is not a user change."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.core import brain
from orchestrator.core.state import AgentOrchestrator
from test_workflow_e2e import git


@pytest.fixture
def app(tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    # brain.db* is deliberately not ignored.
    (tmp_path / ".gitignore").write_text(".ai-company*\n")
    (tmp_path / "app.py").write_text("VALUE = 0\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "baseline")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.config["use_worktree"] = False
    app.config.setdefault("backends", {})["developer_senior"] = "ollama"
    app.config_path.write_text(json.dumps(app.config))
    app.request_path.write_text("Only modify app.py.")
    app.requirements_path.write_text("Only modify app.py.")
    app.plan_path.write_text("Implement app.py after owner approval.")
    app.state.update(
        state="IMPLEMENTING",
        plan_requires_owner_approval=True,
        tasks=[
            {
                "id": "T1",
                "title": "Set VALUE",
                "description": "Set VALUE to 1",
                "target_files": ["app.py"],
                "rd_level": "senior",
                "qa_level": "senior",
                "status": "pending",
            }
        ],
    )
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("rd-senior-1", "senior")], {"T1": "rd-senior-1"})),
    )
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    app.save_state()
    return app


def test_first_ollama_implementation_is_not_blocked_by_creating_company_memory(
    app, monkeypatch
):
    database = app.workspace / "brain.db"
    assert not database.exists()
    app.record_implementation_approval("approve")
    reply = "[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"
    monkeypatch.setattr(app, "call_agent", Mock(return_value=reply))

    app.step_implementing()

    assert database.exists()
    assert app.call_agent.called
    assert app.state["state"] == "TESTING"
    assert "implementation_start" in app.state["implementation_approval"]


def test_company_memory_writes_do_not_change_the_existing_changes_fingerprint(app):
    before = app.existing_changes_snapshot(include_baseline=True)

    brain.remember(app, "lesson", "something")
    (app.workspace / "brain.db-journal").write_bytes(b"journal")
    after = app.existing_changes_snapshot(include_baseline=True)

    assert after == before
    assert "brain.db" not in after["files"]


def test_other_untracked_files_still_change_the_fingerprint(app):
    before = app.existing_changes_snapshot()

    (app.workspace / "notes.txt").write_text("user note\n")
    (app.workspace / "brain.db.bak").write_bytes(b"backup")
    after = app.existing_changes_snapshot()

    assert after["fingerprint"] != before["fingerprint"]
    assert {"notes.txt", "brain.db.bak"} <= set(after["files"])
