"""The delivery preview lists the files the Reviewer never saw in their current form."""

from __future__ import annotations

import json
import os
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.backends import model_calls, vendor_quota
from orchestrator.cli import main
from orchestrator.delivery import verification
from orchestrator.memory import role_memory
from tests.delivery.test_untracked_symlink_dir_evidence import require_symlinks
from tests.helpers.ai_company import write_ai_company
from tests.workflow.test_workflow_e2e import git

APPROVED = {"status": "APPROVED", "feedback": [], "process_feedback": []}
REJECTED = {"status": "REJECTED", "feedback": ["fix it"], "process_feedback": []}
OLD_RECORD = {"baseline": "old", "files": {}}


def _ready_to_review(app):
    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.test_results_path.write_text("1 passed", encoding="utf-8")
    app.state.update(
        state="REVIEWING_CODE",
        workflow_mode="delivery",
        run_id="run-1",
        tasks=[{"id": "T-1", "status": "completed", "target_files": ["answer.py"]}],
    )
    app.save_state()


def _model(app, monkeypatch, verdict=APPROVED, during_review=lambda: None):
    def reply(role, prompt, *args, **kwargs):
        if role == "reviewer":
            during_review()
            return json.dumps(verdict)
        return "Report" if role == "manager" else "- Change"

    routes = Mock(side_effect=reply)
    monkeypatch.setattr(app, "call_role_model_routes", routes)
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    return routes


def _git_app(root, monkeypatch, use_worktree=True):
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )
    git(root, "init", "-b", "master")
    git(root, "config", "user.name", "Offline Test")
    git(root, "config", "user.email", "offline@example.com")
    (root / ".gitignore").write_text(".ai-company*\nbrain*.db*\n")
    (root / "answer.py").write_text("ANSWER = 1\n")
    (root / "other.py").write_text("OTHER = 1\n")
    (root / "run.sh").write_text("#!/bin/sh\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "baseline")
    app = AgentOrchestrator(root)
    app.init_project()
    if use_worktree:
        worktree = str(app.ai_dir / "worktree")
        git(root, "worktree", "add", "-b", "ai-feature-branch", worktree)
    app.config["use_worktree"] = use_worktree
    workspace = app.agent_workspace()
    (workspace / "answer.py").write_text("ANSWER = 2\n")
    (workspace / "new file.py").write_text("NEW = 1\n")
    _ready_to_review(app)
    return app


@pytest.fixture
def git_app(tmp_path, monkeypatch):
    return _git_app(tmp_path, monkeypatch)


def _approve_and_prepare(app, monkeypatch):
    _model(app, monkeypatch)
    app.step_reviewing_code()
    app.step_waiting_for_delivery()
    return app.state["delivery_preview"]


def test_changelog_written_after_approval_is_listed(git_app, monkeypatch):
    _model(git_app, monkeypatch)
    git_app.step_reviewing_code()
    assert git_app._preview_state_fields()["changed_since_review"] == []

    git_app.step_waiting_for_delivery()

    preview = git_app.state["delivery_preview"]
    assert preview["changed_since_review"] == ["CHANGELOG.md"]


def _chmod_run_sh(workspace):
    if os.name == "nt":
        pytest.skip("platform has no executable bit")
    (workspace / "run.sh").chmod(0o755)


LATER_CHANGES = {
    "edit": ("other.py", lambda w: (w / "other.py").write_text("OTHER = 2\n")),
    "delete": ("other.py", lambda w: (w / "other.py").unlink()),
    "chmod": ("run.sh", _chmod_run_sh),
    "revert": ("answer.py", lambda w: (w / "answer.py").write_text("ANSWER = 1\n")),
    "delete-untracked": ("new file.py", lambda w: (w / "new file.py").unlink()),
    "add": ("extra.py", lambda w: (w / "extra.py").write_text("EXTRA = 1\n")),
}


@pytest.mark.parametrize("kind", LATER_CHANGES)
def test_every_kind_of_later_change_is_listed(git_app, monkeypatch, kind):
    _approve_and_prepare(git_app, monkeypatch)
    name, change = LATER_CHANGES[kind]

    change(git_app.agent_workspace())

    preview = git_app.get_delivery_preview()
    assert preview["changed_since_review"] == sorted(["CHANGELOG.md", name])


def test_edit_during_the_review_call_is_listed(git_app, monkeypatch):
    other = git_app.agent_workspace() / "other.py"
    _model(
        git_app,
        monkeypatch,
        during_review=lambda: other.write_text("OTHER = 2\n"),
    )

    git_app.step_reviewing_code()

    assert git_app._preview_state_fields()["changed_since_review"] == ["other.py"]


def test_commit_after_approval_does_not_hide_changes(tmp_path, monkeypatch):
    app = _git_app(tmp_path, monkeypatch, use_worktree=False)
    _approve_and_prepare(app, monkeypatch)

    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "later commit")

    preview = app.get_delivery_preview()
    assert preview["changed_since_review"] == ["CHANGELOG.md"]


def test_run_without_a_review_record_shows_null(git_app, monkeypatch):
    _approve_and_prepare(git_app, monkeypatch)
    git_app.state.pop("reviewed_files", None)
    git_app.save_state()

    preview = git_app.get_delivery_preview()

    assert "changed_since_review" in preview
    assert preview["changed_since_review"] is None


def _plain_app(root, **state):
    write_ai_company(root)
    app = AgentOrchestrator(root)
    app.load_config_and_state()
    _ready_to_review(app)
    app.state.update(state)
    app.save_state()
    return app


def test_non_git_run_shows_null(tmp_path, no_git, monkeypatch):
    app = _plain_app(tmp_path)
    _model(app, monkeypatch)

    app.step_reviewing_code()

    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app._preview_state_fields()["changed_since_review"] is None


def test_rejected_review_drops_an_older_record(git_app, monkeypatch):
    git_app.state["reviewed_files"] = OLD_RECORD
    _model(git_app, monkeypatch, verdict=REJECTED)

    git_app.step_reviewing_code()

    assert git_app.state["state"] == "IMPLEMENTING"
    assert "reviewed_files" not in git_app.state


@pytest.mark.parametrize("reason", ["reject", "reset"])
def test_reset_and_reject_drop_the_record(tmp_path, no_git, reason):
    app = _plain_app(tmp_path, reviewed_files=OLD_RECORD)

    main.clear_run_state(app, "PLANNING", discard_worktree=True, reason=reason)

    assert "reviewed_files" not in app.state


def test_start_drops_the_record(tmp_path, no_git, monkeypatch):
    app = _plain_app(
        tmp_path,
        state="COMPLETED",
        delivery={"delivered": True, "report_done": True},
        reviewed_files=OLD_RECORD,
    )
    from orchestrator.cli import run_lifecycle

    monkeypatch.setattr(run_lifecycle, "_archive_run_files", Mock(return_value=True))
    monkeypatch.setattr(run_lifecycle, "configure_ollama", Mock())
    monkeypatch.setattr(role_memory, "record_outcome", Mock())

    assert run_lifecycle.start_request(app, "Next task")

    assert app.state["state"] == "PLANNING"
    assert "reviewed_files" not in app.state


def test_unreadable_changed_file_pauses_review(git_app, monkeypatch):
    routes = _model(git_app, monkeypatch)
    monkeypatch.setattr(
        verification, "reviewed_files", Mock(side_effect=PermissionError("denied"))
    )

    git_app.step_reviewing_code()

    assert git_app.state["state"] == "WAITING_FOR_OWNER"
    assert git_app.state["resume_state"] == "REVIEWING_CODE"
    assert "Git review evidence failed" in git_app.state["human_review_details"]
    routes.assert_not_called()


def test_preview_goes_stale_after_a_later_edit(git_app, monkeypatch):
    _approve_and_prepare(git_app, monkeypatch)
    git_app.present_delivery_preview()
    assert git_app.validate_delivery_preview() is True

    (git_app.agent_workspace() / "other.py").write_text("OTHER = 2\n")

    with pytest.raises(RuntimeError, match="changed since delivery preview"):
        git_app.validate_delivery_preview()


def test_reviewed_deletion_stays_clean_and_restoring_to_baseline_is_listed(
    git_app, monkeypatch
):
    workspace = git_app.agent_workspace()
    (workspace / "other.py").unlink()
    _model(git_app, monkeypatch)

    git_app.step_reviewing_code()
    assert git_app._preview_state_fields()["changed_since_review"] == []

    # Restoring the exact baseline bytes removes the file from `git diff baseline`,
    # so it must still be caught via the recorded reviewed_files keys.
    (workspace / "other.py").write_text("OTHER = 1\n")
    assert git_app._preview_state_fields()["changed_since_review"] == ["other.py"]


def test_symlink_changes_are_tracked_by_target_and_mode_without_following(
    git_app, monkeypatch
):
    require_symlinks()
    workspace = git_app.agent_workspace()
    link = workspace / "lnk"
    os.symlink("other.py", link)
    _approve_and_prepare(git_app, monkeypatch)

    # Editing the target file must not flag the symlink itself.
    (workspace / "other.py").write_text("OTHER = 2\n")
    assert git_app.get_delivery_preview()["changed_since_review"] == [
        "CHANGELOG.md",
        "other.py",
    ]

    # Retargeting the symlink flags the symlink.
    (workspace / "other.py").write_text("OTHER = 1\n")
    link.unlink()
    os.symlink("answer.py", link)
    assert git_app.get_delivery_preview()["changed_since_review"] == [
        "CHANGELOG.md",
        "lnk",
    ]

    # Replacing the symlink with a regular file containing the old target text
    # changes its Git mode (120000 -> 100644) and must be listed.
    link.unlink()
    link.write_text("other.py")
    assert git_app.get_delivery_preview()["changed_since_review"] == [
        "CHANGELOG.md",
        "lnk",
    ]


def test_broken_and_non_utf8_symlink_targets_hash_safely(git_app, monkeypatch):
    require_symlinks()
    workspace = git_app.agent_workspace()
    broken = workspace / "broken_lnk"
    os.symlink("missing-target", broken)
    raw_link = workspace / "raw_lnk"
    created_raw = False
    if os.name != "nt":
        try:
            os.symlink(os.fsdecode(b"bad-\xff-target"), raw_link)
            created_raw = True
        except OSError:
            created_raw = False

    _model(git_app, monkeypatch)
    git_app.step_reviewing_code()

    # Fingerprint and state persistence require UTF-8-safe values in reviewed_files.
    assert git_app._preview_state_fields()["changed_since_review"] == []
    assert git_app.state["reviewed_files"]["files"]["broken_lnk"].startswith("120000:")
    if created_raw:
        assert git_app.state["reviewed_files"]["files"]["raw_lnk"].startswith("120000:")

    broken.unlink()
    os.symlink("other-missing-target", broken)
    assert git_app._preview_state_fields()["changed_since_review"] == ["broken_lnk"]


def test_non_ascii_paths_with_spaces_are_tracked_under_quotepath(git_app, monkeypatch):
    workspace = git_app.agent_workspace()
    git(workspace, "config", "core.quotePath", "true")
    nested = workspace / "sub dir" / "café.py"
    nested.parent.mkdir()
    nested.write_text("V = 1\n")

    _model(git_app, monkeypatch)
    git_app.step_reviewing_code()
    assert git_app._preview_state_fields()["changed_since_review"] == []

    nested.write_text("V = 2\n")
    assert git_app._preview_state_fields()["changed_since_review"] == [
        "sub dir/café.py"
    ]


def test_orchestrator_owned_files_are_excluded_from_changed_since_review(
    tmp_path, monkeypatch
):
    app = _git_app(tmp_path, monkeypatch, use_worktree=False)
    # Remove .ai-company* from .gitignore so Git reports it as untracked.
    (tmp_path / ".gitignore").write_text("brain*.db*\n")
    git(tmp_path, "add", ".gitignore")
    git(tmp_path, "commit", "-m", "unignore internal dir")

    _model(app, monkeypatch)
    app.step_reviewing_code()
    (app.ai_dir / "internal-extra.txt").write_text("orchestrator internal\n")

    assert app._preview_state_fields()["changed_since_review"] == []


def test_merging_base_branch_after_approval_uses_stored_baseline(tmp_path, monkeypatch):
    app = _git_app(tmp_path, monkeypatch, use_worktree=True)
    _approve_and_prepare(app, monkeypatch)

    # Advance master and merge it into the feature worktree so a fresh merge-base
    # would move forward and hide the merged edit.
    (tmp_path / "other.py").write_text("OTHER = from master\n")
    git(tmp_path, "add", "other.py")
    git(tmp_path, "commit", "-m", "master update")
    git(app.agent_workspace(), "merge", "master", "-m", "merge master")

    preview = app.get_delivery_preview()
    assert preview["changed_since_review"] == ["CHANGELOG.md", "other.py"]


def test_pre_upgrade_preview_without_changed_since_review_is_stale(
    git_app, monkeypatch
):
    _approve_and_prepare(git_app, monkeypatch)
    git_app.present_delivery_preview()

    # Simulate a preview persisted before this feature existed.
    git_app.state.pop("reviewed_files", None)
    git_app.state["delivery_preview"].pop("changed_since_review", None)
    git_app.state["delivery_preview"][
        "state_fingerprint"
    ] = git_app._delivery_state_fingerprint()
    git_app.save_state()

    with pytest.raises(RuntimeError, match="changed since delivery preview"):
        git_app.validate_delivery_preview()


def test_non_git_delivery_preview_with_acceptance_criteria_shows_null(
    tmp_path, no_git, monkeypatch
):
    app = _plain_app(
        tmp_path,
        acceptance_criteria=[
            {
                "id": "AC-01",
                "requirement": "Verify output",
                "kind": "manual",
                "check": "Check output",
                "task_ids": ["T-1"],
            }
        ],
    )
    app.record_implementation_approval("approve")
    _model(app, monkeypatch)

    app.step_reviewing_code()
    preview = app.get_delivery_preview()

    assert preview["scheduled_operation"] == "confirm_without_merge"
    assert "changed_since_review" in preview
    assert preview["changed_since_review"] is None


@pytest.mark.parametrize("mode", ["process_feedback", "invalid_json", "git_error"])
def test_interrupted_review_drops_older_record(git_app, monkeypatch, mode):
    git_app.state["reviewed_files"] = OLD_RECORD
    git_app.save_state()

    if mode == "process_feedback":
        verdict = {
            "status": "REJECTED",
            "feedback": [],
            "process_feedback": ["owner must decide"],
        }
        _model(git_app, monkeypatch, verdict=verdict)
    elif mode == "invalid_json":
        git_app.config["ollama_router_enabled"] = False
        git_app.config["role_model_routes"]["reviewer"] = [["codex", "auto"]]
        git_app.config_path.write_text(json.dumps(git_app.config), encoding="utf-8")
        monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
        monkeypatch.setattr(git_app, "consult_specialists", Mock(return_value=""))
        monkeypatch.setitem(model_calls.ADAPTERS, "codex", Mock(return_value="bad"))
    else:
        _model(git_app, monkeypatch)
        monkeypatch.setattr(
            verification, "reviewed_files", Mock(side_effect=RuntimeError("git failed"))
        )

    if mode == "invalid_json":
        git_app.run_to_end()
    else:
        git_app.step_reviewing_code()

    assert git_app.state["state"] == "WAITING_FOR_OWNER"
    assert "reviewed_files" not in git_app.state
    assert "reviewed_files" not in git_app.read_state_snapshot()


def test_changed_since_review_propagates_git_errors(git_app, monkeypatch):
    _model(git_app, monkeypatch)
    git_app.step_reviewing_code()
    git_app.state["reviewed_files"]["baseline"] = "0" * 40

    with pytest.raises(RuntimeError, match="Git delivery check failed"):
        verification.changed_since_review(git_app)


def test_research_run_approval_still_completes_without_delivery(git_app, monkeypatch):
    git_app.state["workflow_mode"] = "research"
    git_app.save_state()
    _model(git_app, monkeypatch)

    git_app.step_reviewing_code()

    assert git_app.state["state"] == "COMPLETED"
    assert "delivery" not in git_app.state
    assert "answer.py" in git_app.state["reviewed_files"]["files"]


def test_real_unreadable_file_pauses_review_without_calling_model(git_app, monkeypatch):
    if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("platform or root user ignores chmod 0o000")
    routes = _model(git_app, monkeypatch)
    target = git_app.agent_workspace() / "answer.py"
    target.chmod(0o000)
    try:
        git_app.step_reviewing_code()
    finally:
        target.chmod(0o644)

    assert git_app.state["state"] == "WAITING_FOR_OWNER"
    assert git_app.state["resume_state"] == "REVIEWING_CODE"
    assert "Git review evidence failed" in git_app.state["human_review_details"]
    routes.assert_not_called()
