"""The orchestrator's own company-memory DB is not a user change."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.core.state import AgentOrchestrator
from orchestrator.memory import brain, memory_inject
from tests.workflow.test_workflow_e2e import git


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

    def call_agent(role, prompt, system_prompt=None, *args, **kwargs):
        # The real call_agent reads role memory here, which creates brain.db.
        memory_inject.system_prompt_for(app, role, system_prompt)
        return reply

    monkeypatch.setattr(app, "call_agent", Mock(side_effect=call_agent))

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


def test_all_sqlite_sidecars_excluded_from_baseline_and_pre_existing_changes(app):
    brain.remember(app, "lesson", "initial")
    for suffix in ("-journal", "-wal", "-shm"):
        (app.workspace / f"brain.db{suffix}").write_bytes(b"sidecar")

    before = app.existing_changes_snapshot(include_baseline=True)
    db_files = {"brain.db", "brain.db-journal", "brain.db-wal", "brain.db-shm"}
    assert db_files.isdisjoint(before["files"])
    assert db_files.isdisjoint(before["file_baseline"])
    assert db_files.isdisjoint(before["pre_existing_changes"])

    brain.remember(app, "lesson", "updated")
    (app.workspace / "brain.db-wal").write_bytes(b"wal-updated")
    (app.workspace / "brain.db-shm").write_bytes(b"shm-updated")
    (app.workspace / "brain.db-journal").unlink(missing_ok=True)

    assert app.existing_changes_snapshot(include_baseline=True) == before


@pytest.mark.parametrize("use_absolute", [False, True])
def test_custom_brain_db_path_excluded_and_default_name_tracked(app, use_absolute):
    custom_dir = app.workspace / "memory"
    custom_dir.mkdir()
    custom_path = custom_dir / "company.sqlite"
    app.config["brain_db"] = (
        str(custom_path) if use_absolute else "memory/company.sqlite"
    )
    app.config_path.write_text(json.dumps(app.config))

    before = app.existing_changes_snapshot(include_baseline=True)
    brain.remember(app, "lesson", "custom location")
    (custom_dir / "company.sqlite-wal").write_bytes(b"wal")
    (custom_dir / "company.sqlite-shm").write_bytes(b"shm")

    after_db = app.existing_changes_snapshot(include_baseline=True)
    assert after_db == before
    assert "memory/company.sqlite" not in after_db["files"]

    (app.workspace / "brain.db").write_bytes(b"user file with default db name")
    after_user = app.existing_changes_snapshot(include_baseline=True)
    assert after_user["fingerprint"] != before["fingerprint"]
    assert "brain.db" in after_user["files"]
    assert "brain.db" in after_user["pre_existing_changes"]


def test_external_brain_db_does_not_exclude_workspace_brain_db(app, tmp_path_factory):
    external_dir = tmp_path_factory.mktemp("external_brain")
    app.config["brain_db"] = str(external_dir / "brain.db")
    app.config_path.write_text(json.dumps(app.config))

    before = app.existing_changes_snapshot(include_baseline=True)
    brain.remember(app, "lesson", "stored outside workspace")
    assert app.existing_changes_snapshot(include_baseline=True) == before

    (app.workspace / "brain.db").write_bytes(b"user file in workspace")
    after = app.existing_changes_snapshot(include_baseline=True)
    assert after["fingerprint"] != before["fingerprint"]
    assert "brain.db" in after["files"]
    assert "brain.db" in after["pre_existing_changes"]


def test_same_filename_in_subdirectory_is_still_tracked_as_user_change(app):
    before = app.existing_changes_snapshot(include_baseline=True)
    nested = app.workspace / "nested"
    nested.mkdir()
    (nested / "brain.db").write_bytes(b"nested db")
    (nested / "brain.db-wal").write_bytes(b"nested wal")

    after = app.existing_changes_snapshot(include_baseline=True)
    assert after["fingerprint"] != before["fingerprint"]
    assert {"nested/brain.db", "nested/brain.db-wal"} <= set(after["files"])
    assert {"nested/brain.db", "nested/brain.db-wal"} <= set(
        after["pre_existing_changes"]
    )


def test_worktree_mode_does_not_exclude_brain_db_inside_worktree(app):
    app.config["use_worktree"] = True
    app.config_path.write_text(json.dumps(app.config))
    app.setup_worktree()
    worktree = app.agent_workspace()
    assert worktree != app.workspace

    before = app.existing_changes_snapshot(include_baseline=True)
    brain.remember(app, "lesson", "stored in main workspace")
    assert app.existing_changes_snapshot(include_baseline=True) == before

    (worktree / "brain.db").write_bytes(b"user file inside worktree")
    after = app.existing_changes_snapshot(include_baseline=True)
    assert after["fingerprint"] != before["fingerprint"]
    assert "brain.db" in after["files"]
    assert "brain.db" in after["pre_existing_changes"]


def test_symlinked_workspace_parent_still_excludes_company_memory(tmp_path):
    real_root = tmp_path / "real_root"
    repo = real_root / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-b", "master")
    git(repo, "config", "user.name", "Offline Test")
    git(repo, "config", "user.email", "offline@example.com")
    (repo / ".gitignore").write_text(".ai-company*\n")
    (repo / "app.py").write_text("VALUE = 0\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")

    link_root = tmp_path / "link_root"
    link_root.symlink_to(real_root)
    linked_repo = link_root / "repo"

    linked_app = AgentOrchestrator(linked_repo)
    linked_app.init_project()
    linked_app.config["use_worktree"] = False
    linked_app.config["brain_db"] = str((repo / "brain.db").resolve())
    linked_app.config_path.write_text(json.dumps(linked_app.config))
    linked_app.request_path.write_text("Only modify app.py.")
    linked_app.plan_path.write_text("Implement app.py.")
    linked_app.state["tasks"] = [{"id": "T1", "target_files": ["app.py"]}]

    before = linked_app.existing_changes_snapshot(include_baseline=True)
    brain.remember(linked_app, "lesson", "through symlinked parent")
    (linked_repo / "brain.db-wal").write_bytes(b"wal")
    after = linked_app.existing_changes_snapshot(include_baseline=True)

    assert after == before
    assert "brain.db" not in after["files"]


def test_unignored_ai_dir_remains_excluded_from_snapshot(app):
    (app.workspace / ".gitignore").write_text("")
    git(app.workspace, "add", ".gitignore")
    git(app.workspace, "commit", "-m", "stop ignoring ai dir")
    (app.ai_dir / "ephemeral.tmp").write_text("internal\n")

    snapshot = app.existing_changes_snapshot(include_baseline=True)
    assert not any(path.startswith(".ai-company") for path in snapshot["files"])
    assert not any(
        path.startswith(".ai-company") for path in snapshot["pre_existing_changes"]
    )


def test_mutating_existing_company_memory_after_approval_does_not_block_implementation(
    app, monkeypatch
):
    brain.remember(app, "lesson", "from prior run")
    app.record_implementation_approval("approve")

    brain.remember(app, "lesson", "written after approval")
    (app.workspace / "brain.db-wal").write_bytes(b"wal")
    (app.workspace / "brain.db-shm").write_bytes(b"shm")

    reply = "[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"
    monkeypatch.setattr(app, "call_agent", Mock(return_value=reply))

    app.step_implementing()

    assert app.call_agent.called
    assert app.state["state"] == "TESTING"
    assert "implementation_start" in app.state["implementation_approval"]
