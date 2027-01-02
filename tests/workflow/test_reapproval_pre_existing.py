"""Re-approval after a mid-run re-plan must not report the run's own writes as pre-existing."""

import hashlib
import json
from unittest.mock import Mock

import pytest

from orchestrator.core.errors import ImplementationApprovalError
from orchestrator.core.state import AgentOrchestrator
from tests.workflow.test_workflow_e2e import git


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


def test_reapproval_preserves_content_binding_for_run_written_files(app):
    approve(app)
    app.prepare_implementation()
    (app.workspace / "app.py").write_text("VALUE = 2\n")
    replan(app)

    second = approve(app)
    baseline = second["baseline"]

    assert "app.py" not in baseline["pre_existing_changes"]
    assert "app.py" in baseline["files"]
    assert (
        baseline["file_baseline"]["app.py"]["sha256"]
        == hashlib.sha256(b"VALUE = 2\n").hexdigest()
    )

    (app.workspace / "app.py").write_text("VALUE = 3\n")
    with pytest.raises(ImplementationApprovalError, match="baseline changed"):
        app.prepare_implementation()


def test_reapproval_unions_run_written_paths_across_multiple_replans(app):
    approve(app)
    app.prepare_implementation()
    (app.workspace / "app.py").write_text("VALUE = 2\n")

    app.plan_path.write_text("Re-plan 1: add helper.py.")
    app.state["tasks"][0]["target_files"] = ["app.py", "helper.py"]
    second = approve(app)
    assert second["baseline"]["pre_existing_changes"] == []
    app.prepare_implementation()
    (app.workspace / "helper.py").write_text("VALUE = 2\n")
    (app.workspace / "untargeted.py").write_text("USER = 1\n")

    app.plan_path.write_text("Re-plan 2: keep both targets.")
    third = approve(app)
    changes = third["baseline"]["pre_existing_changes"]

    assert "app.py" not in changes
    assert "helper.py" not in changes
    assert "untargeted.py" in changes
    assert len(app.state["implementation_approval_history"]) == 2
    app.prepare_implementation()


def test_reapproval_after_explicit_revoke_and_dropped_target(app):
    approve(app)
    app.prepare_implementation()
    (app.workspace / "app.py").write_text("VALUE = 2\n")
    app.revoke_implementation_approval()
    assert "implementation_approval" not in app.state

    app.plan_path.write_text("Re-plan: switch target to helper.py.")
    app.state["tasks"][0]["target_files"] = ["helper.py"]
    second = approve(app)

    assert "app.py" not in second["baseline"]["pre_existing_changes"]
    assert "app.py" in second["baseline"]["files"]
    app.prepare_implementation()


def test_reapproval_excludes_untracked_file_created_during_started_approval(app):
    app.state["tasks"][0]["target_files"] = ["new_module.py"]
    assert approve(app)["baseline"]["pre_existing_changes"] == []
    app.prepare_implementation()
    (app.workspace / "new_module.py").write_text("CREATED = True\n")
    replan(app)

    second = approve(app)

    assert "new_module.py" not in second["baseline"]["pre_existing_changes"]
    assert "new_module.py" in second["baseline"]["files"]
    app.prepare_implementation()


def test_reapproval_tolerates_legacy_and_malformed_history_records(app):
    approve(app)
    app.prepare_implementation()
    (app.workspace / "app.py").write_text("VALUE = 2\n")
    app.state["implementation_approval_history"] = [
        None,
        "legacy-entry",
        {
            "approval_id": "legacy-bad-baseline",
            "implementation_start": {"started_at": 1.0},
            "baseline": "invalid",
            "target_files": ["ignored.py"],
        },
    ]
    snapshot = app.existing_changes_snapshot(include_baseline=True)
    assert "app.py" not in snapshot["pre_existing_changes"]

    app.state["implementation_approval_history"] = [
        {"approval_id": "legacy-no-start", "target_files": ["helper.py"]},
        {
            "approval_id": "legacy-no-baseline",
            "implementation_start": {"started_at": 1.0},
            "target_files": ["ignored.py"],
        },
        {
            "approval_id": "legacy-empty-baseline",
            "implementation_start": {"started_at": 1.0},
            "baseline": {},
        },
    ]
    replan(app)

    second = approve(app)

    assert "app.py" not in second["baseline"]["pre_existing_changes"]
    app.prepare_implementation()


def test_reapproval_persists_across_restart(app):
    approve(app)
    app.prepare_implementation()
    (app.workspace / "app.py").write_text("VALUE = 2\n")
    replan(app)
    approve(app)

    reloaded = AgentOrchestrator(app.workspace)
    reloaded.load_config_and_state()

    assert (
        "app.py"
        not in reloaded.state["implementation_approval"]["baseline"][
            "pre_existing_changes"
        ]
    )
    reloaded.prepare_implementation()
