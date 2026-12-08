"""Re-approval after a mid-run re-plan must not report the run's own writes as pre-existing."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.core.state import AgentOrchestrator
from test_workflow_e2e import git


@pytest.fixture
def app(tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\nbrain.db*\n")
    (tmp_path / "app.py").write_text("VALUE = 1\n")
    (tmp_path / "helper.py").write_text("VALUE = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "baseline")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.config["use_worktree"] = False
    app.config_path.write_text(json.dumps(app.config))
    app.request_path.write_text("Only modify app.py and run offline regression.")
    app.plan_path.write_text("Implement app.py after owner approval.")
    app.state["tasks"] = [{"id": "T1", "target_files": ["app.py"]}]
    monkeypatch.setattr(
        app, "call_agent", Mock(side_effect=AssertionError("Unexpected model"))
    )
    return app


def approve(app):
    app.record_implementation_approval("approve")
    return app.state["implementation_approval"]


def replan(app):
    app.plan_path.write_text("Manager re-plan with the same targets.")


def test_reapproval_excludes_files_written_by_the_run(app):
    first = approve(app)
    assert first["baseline"]["pre_existing_changes"] == []
    app.prepare_implementation()
    (app.workspace / "app.py").write_text("VALUE = 2\n")
    replan(app)

    second = approve(app)

    assert second["approval_id"] != first["approval_id"]
    assert "app.py" not in second["baseline"]["pre_existing_changes"]
    assert len(app.state["implementation_approval_history"]) == 1
    app.prepare_implementation()


def test_reapproval_keeps_user_changes_from_before_first_approval(app):
    app.state["tasks"][0]["target_files"] = ["app.py", "helper.py"]
    (app.workspace / "helper.py").write_text("VALUE = 2\n")
    assert "helper.py" in approve(app)["baseline"]["pre_existing_changes"]
    app.prepare_implementation()
    (app.workspace / "app.py").write_text("VALUE = 2\n")
    replan(app)

    changes = approve(app)["baseline"]["pre_existing_changes"]

    assert "helper.py" in changes
    assert "app.py" not in changes


def test_unstarted_prior_approval_does_not_exempt_files(app):
    approve(app)
    (app.workspace / "app.py").write_text("VALUE = 2\n")
    replan(app)

    assert "app.py" in approve(app)["baseline"]["pre_existing_changes"]
