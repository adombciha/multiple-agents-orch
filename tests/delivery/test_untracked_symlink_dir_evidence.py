"""Name the real cause when Git cannot diff an untracked directory symlink."""

import json
import os
import shlex
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from orchestrator.cli.owner_actions import apply_continue
from orchestrator.core.state import AgentOrchestrator
from tests.workflow.test_workflow_e2e import git


def require_symlinks():
    with tempfile.TemporaryDirectory() as directory:
        try:
            os.symlink(directory, Path(directory) / "probe")
        except (OSError, NotImplementedError):
            pytest.skip("platform cannot create symlinks")


def make_repo(repo):
    git(repo, "init", "-b", "master")
    git(repo, "config", "user.name", "Offline Test")
    git(repo, "config", "user.email", "offline@example.com")
    (repo / ".gitignore").write_text(".ai-company*\nbrain.db*\n/data/eph/\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "shared baseline")
    app = AgentOrchestrator(repo)
    app.init_project()
    return app


def link_directory(workspace, outside):
    (outside / "file.txt").write_text("outside\n")
    (workspace / "data").mkdir()
    os.symlink(outside, workspace / "data" / "eph", target_is_directory=True)


def test_untracked_symlink_to_directory_names_cause_and_remedy(
    tmp_path, tmp_path_factory
):
    require_symlinks()
    app = make_repo(tmp_path)
    link_directory(tmp_path, tmp_path_factory.mktemp("outside"))
    status = git(tmp_path, "status", "--short", "--untracked-files=all")

    with pytest.raises(RuntimeError) as error:
        app.reviewer._untracked_diffs(status)

    message = str(error.value)
    assert "data/eph" in message
    assert "symlink" in message
    assert "trailing slash" in message
    assert "ignore it as /data/eph without the slash" in message
    assert "data/eph/null" not in message


def test_reviewer_pauses_with_symlink_remedy_without_calling_model(
    tmp_path, tmp_path_factory, monkeypatch
):
    require_symlinks()
    app = make_repo(tmp_path)
    worktree = app.ai_dir / "worktree"
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", str(worktree))
    link_directory(worktree, tmp_path_factory.mktemp("outside"))
    app.requirements_path.write_text("Add data")
    app.plan_path.write_text("Implement the requested data")
    app.test_results_path.write_text("Tests passed in feature worktree")
    call = Mock()
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(app, "call_agent", call)
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )

    app.step_reviewing_code()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    details = app.state["human_review_details"]
    assert "Git review evidence failed" in details
    assert "symlink" in details
    assert "trailing slash" in details
    call.assert_not_called()


def test_untracked_symlink_to_file_is_still_diffed(tmp_path):
    require_symlinks()
    app = make_repo(tmp_path)
    (tmp_path / "real.txt").write_text("real\n")
    os.symlink("real.txt", tmp_path / "lnk")

    diffs = app.reviewer._untracked_diffs("?? lnk\n")

    assert len(diffs) == 1
    assert "new file mode 120000" in diffs[0]
    assert "+real.txt" in diffs[0]


def test_quoted_untracked_directory_symlink_names_unquoted_cause_and_remedy(
    tmp_path, tmp_path_factory
):
    require_symlinks()
    app = make_repo(tmp_path)
    git(tmp_path, "config", "core.quotePath", "true")
    outside = tmp_path_factory.mktemp("outside")
    (outside / "file.txt").write_text("outside\n")
    (tmp_path / "sub dir").mkdir()
    os.symlink(outside, tmp_path / "sub dir" / "café link", target_is_directory=True)

    status = git(tmp_path, "status", "--short", "--untracked-files=all")
    assert '"' in status

    with pytest.raises(RuntimeError) as error:
        app.reviewer._untracked_diffs(status)

    message = str(error.value)
    assert "sub dir/café link" in message
    assert "symlink" in message
    assert "trailing slash" in message
    assert "/sub dir/café link" in message
    assert "/null" not in message


def test_broken_untracked_symlink_keeps_going_through_git(tmp_path):
    require_symlinks()
    app = make_repo(tmp_path)
    os.symlink("missing_target", tmp_path / "broken_lnk")

    diffs = app.reviewer._untracked_diffs("?? broken_lnk\n")

    assert len(diffs) == 1
    assert "new file mode 120000" in diffs[0]
    assert "+missing_target" in diffs[0]


def test_chained_symlink_to_directory_names_cause_and_remedy(
    tmp_path, tmp_path_factory
):
    require_symlinks()
    app = make_repo(tmp_path)
    outside = tmp_path_factory.mktemp("outside")
    (outside / "file.txt").write_text("outside\n")
    os.symlink(outside, tmp_path / "mid_lnk", target_is_directory=True)
    os.symlink("mid_lnk", tmp_path / "top_lnk")

    with pytest.raises(RuntimeError) as error:
        app.reviewer._untracked_diffs("?? top_lnk\n")

    message = str(error.value)
    assert "top_lnk" in message
    assert "symlink" in message
    assert "trailing slash" in message
    assert "/top_lnk" in message
    assert "top_lnk/null" not in message


def test_orchestrator_owned_directory_symlink_is_skipped(tmp_path, tmp_path_factory):
    require_symlinks()
    app = make_repo(tmp_path)
    outside = tmp_path_factory.mktemp("outside")
    (outside / "file.txt").write_text("outside\n")
    os.symlink(outside, app.ai_dir / "dir_link", target_is_directory=True)

    diffs = app.reviewer._untracked_diffs(f"?? {app.ai_dir.name}/dir_link\n")

    assert diffs == []


def test_untracked_diffs_checks_agent_workspace_not_main_repo(
    tmp_path, tmp_path_factory
):
    require_symlinks()
    app = make_repo(tmp_path)
    worktree = app.ai_dir / "worktree"
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", str(worktree))
    link_directory(tmp_path, tmp_path_factory.mktemp("outside"))
    (worktree / "data").mkdir()
    (worktree / "data" / "eph").write_text("regular file in worktree\n")

    diffs = app.reviewer._untracked_diffs("?? data/eph\n")

    assert len(diffs) == 1
    assert "+regular file in worktree" in diffs[0]


def test_qa_evidence_pauses_with_symlink_remedy_when_target_is_dir_symlink(
    tmp_path, tmp_path_factory, monkeypatch
):
    require_symlinks()
    app = make_repo(tmp_path)
    worktree = app.ai_dir / "worktree"
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", str(worktree))
    link_directory(worktree, tmp_path_factory.mktemp("outside"))
    app.request_path.write_text("Add data/eph")
    app.requirements_path.write_text("Add data/eph")
    app.plan_path.write_text("Add data/eph")
    app.config["test_command"] = f"{shlex.quote(sys.executable)} -c pass"
    app.state.update(
        state="TESTING",
        tasks=[
            {
                "id": "T1",
                "description": "Add data/eph",
                "status": "completed",
                "target_files": ["data/eph"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    call = Mock()
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "call_agent", call)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.roles.qa.scoring.record_event", Mock())
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )

    app.step_testing()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "TESTING"
    details = app.state["human_review_details"]
    assert "Git QA evidence failed" in details
    assert "data/eph" in details
    assert "symlink" in details
    assert "trailing slash" in details
    assert "/data/eph" in details
    assert "data/eph/null" not in details
    call.assert_not_called()


def test_delivery_evidence_raises_symlink_remedy_without_calling_manager(
    tmp_path, tmp_path_factory, monkeypatch
):
    require_symlinks()
    app = make_repo(tmp_path)
    worktree = app.ai_dir / "worktree"
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", str(worktree))
    link_directory(worktree, tmp_path_factory.mktemp("outside"))
    app.request_path.write_text("Add data")
    app.requirements_path.write_text("Implement the requested data")
    app.state["state"] = "WAITING_FOR_DELIVERY"
    call_manager = Mock()
    monkeypatch.setattr(app.manager, "call_manager", call_manager)
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )

    with pytest.raises(RuntimeError) as error:
        app.manager.step_waiting_for_delivery()

    message = str(error.value)
    assert "data/eph" in message
    assert "symlink" in message
    assert "trailing slash" in message
    assert "/data/eph" in message
    assert "data/eph/null" not in message
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    call_manager.assert_not_called()


def test_removing_trailing_slash_in_gitignore_and_resuming_unblocks_review(
    tmp_path, tmp_path_factory, monkeypatch
):
    require_symlinks()
    app = make_repo(tmp_path)
    worktree = app.ai_dir / "worktree"
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", str(worktree))
    link_directory(worktree, tmp_path_factory.mktemp("outside"))
    app.requirements_path.write_text("Add data")
    app.plan_path.write_text("Implement the requested data")
    app.test_results_path.write_text("Tests passed in feature worktree")
    app.state.update(
        state="REVIEWING_CODE",
        tasks=[{"id": "T1", "target_files": [".gitignore"], "status": "completed"}],
    )
    approved = json.dumps(
        {"status": "APPROVED", "feedback": [], "process_feedback": []}
    )
    call = Mock(return_value=approved)
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    monkeypatch.setattr(app, "call_agent", call)
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )

    app.step_reviewing_code()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    call.assert_not_called()

    # Owner applies the documented remedy: drop the trailing slash and resume.
    (worktree / ".gitignore").write_text(".ai-company*\nbrain.db*\n/data/eph\n")
    assert apply_continue(app)
    assert app.state["state"] == "REVIEWING_CODE"

    app.step_reviewing_code()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    call.assert_called_once()
