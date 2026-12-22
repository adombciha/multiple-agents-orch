import subprocess

import pytest

from orchestrator.core.delivery import DeliveryError, deliver, delivery_preview
from orchestrator.core.errors import DeliveryRepairQueued
from orchestrator.core.state import AgentOrchestrator
from test_run_command_encoding import _git, _init_git_project_with_worktree


def _project(tmp_path, monkeypatch, initial_files):
    app, worktree = _init_git_project_with_worktree(
        tmp_path, monkeypatch, initial_files
    )
    app.base_branch = "master"
    app.has_git = True
    return app, worktree


def _task_commit(worktree, content=b"A = 2\n"):
    (worktree / "a.py").write_bytes(content)
    _git(worktree, "commit", "-qam", "task")


def _owner_commit(root, relative, content):
    (root / relative).write_bytes(content)
    _git(root, "add", relative)
    _git(root, "commit", "-qm", "owner")


def test_waiting_delivery_preview_ignores_target_commits_made_during_run(
    tmp_path, monkeypatch
):
    app, worktree = _project(tmp_path, monkeypatch, {"a.py": b"A = 1\n"})
    _task_commit(worktree)
    _owner_commit(tmp_path, "owner_feature.py", b"B = 1\n")
    app.state["state"] = "WAITING_FOR_DELIVERY"

    preview = app._build_delivery_preview("merge")

    assert "owner_feature.py" not in preview["diff_stat"]
    assert "owner_feature.py" not in preview["tracked_files"]
    assert preview["tracked_files"]["a.py"] == "A = 2\n"


def test_waiting_delivery_preview_diff_check_ignores_owner_whitespace_cleanup(
    tmp_path, monkeypatch
):
    app, worktree = _project(
        tmp_path,
        monkeypatch,
        {"a.py": b"A = 1\n", "legacy.txt": b"old line   \nkeep\n"},
    )
    _task_commit(worktree)
    _owner_commit(tmp_path, "legacy.txt", b"keep\n")
    app.state["state"] = "WAITING_FOR_DELIVERY"

    app._build_delivery_preview("merge")

    assert not [
        task
        for task in app.state.get("tasks", [])
        if task["id"].startswith("FIX-DELIVERY-")
    ]


def test_waiting_delivery_preview_still_reports_task_whitespace_errors(
    tmp_path, monkeypatch
):
    app, worktree = _project(tmp_path, monkeypatch, {"a.py": b"A = 1\n"})
    _task_commit(worktree, b"A = 2   \n")
    _owner_commit(tmp_path, "owner_feature.py", b"B = 1\n")
    app.state["state"] = "WAITING_FOR_DELIVERY"

    with pytest.raises(RuntimeError, match="diff --check"):
        app._build_delivery_preview("merge")


def test_completed_delivery_preview_ignores_target_commits_made_during_run(
    tmp_path, monkeypatch
):
    app, worktree = _project(tmp_path, monkeypatch, {"a.py": b"A = 1\n"})
    _task_commit(worktree)
    _owner_commit(tmp_path, "owner_feature.py", b"B = 1\n")
    app.state = {"state": "COMPLETED", "delivery": {"delivered": False}}

    preview = delivery_preview(app)

    assert not [line for line in preview["files"] if "owner_feature.py" in line]
    assert "owner_feature.py" not in preview["diff_stat"]
    assert "M\ta.py" in preview["files"]


def test_completed_delivery_preview_includes_uncommitted_worktree_changes(
    tmp_path, monkeypatch
):
    app, worktree = _project(tmp_path, monkeypatch, {"a.py": b"A = 1\n"})
    (worktree / "a.py").write_bytes(b"A = 2\n")
    _owner_commit(tmp_path, "owner_feature.py", b"B = 1\n")
    app.state = {"state": "COMPLETED", "delivery": {"delivered": False}}

    assert "M\ta.py" in delivery_preview(app)["files"]


def test_previews_handle_target_modifications_and_deletions_without_hiding_task_deletions(
    tmp_path, monkeypatch
):
    app, worktree = _project(
        tmp_path,
        monkeypatch,
        {
            "a.py": b"A = 1\n",
            "owner_shared.py": b"X = 1\n",
            "owner_deleted.py": b"OLD\n",
            "task_deleted.py": b"BYE\n",
        },
    )
    (worktree / "a.py").write_bytes(b"A = 2\n")
    (worktree / "task_new.py").write_bytes(b"NEW\n")
    _git(worktree, "add", "a.py", "task_new.py")
    _git(worktree, "rm", "-q", "task_deleted.py")
    _git(worktree, "commit", "-qm", "task changes")

    (tmp_path / "owner_shared.py").write_bytes(b"X = 99\n")
    _git(tmp_path, "add", "owner_shared.py")
    _git(tmp_path, "rm", "-q", "owner_deleted.py")
    _git(tmp_path, "commit", "-qm", "owner changes")

    app.state["state"] = "WAITING_FOR_DELIVERY"
    waiting = app._build_delivery_preview("merge")

    assert waiting["tracked_files"] == {
        "a.py": "A = 2\n",
        "task_new.py": "NEW\n",
        "task_deleted.py": None,
    }
    assert "owner_shared.py" not in waiting["diff_stat"]
    assert "owner_deleted.py" not in waiting["diff_stat"]
    assert "task_new.py" in waiting["diff_stat"]
    assert "task_deleted.py" in waiting["diff_stat"]

    app.state = {"state": "COMPLETED", "delivery": {"delivered": False}}
    completed = delivery_preview(app)

    assert set(completed["files"]) == {
        "M\ta.py",
        "A\ttask_new.py",
        "D\ttask_deleted.py",
    }
    assert "owner_shared.py" not in completed["diff_stat"]
    assert "owner_deleted.py" not in completed["diff_stat"]


def test_waiting_preview_confirmation_survives_prior_target_commit_but_rejects_post_preview_commit(
    tmp_path, monkeypatch
):
    app, worktree = _project(tmp_path, monkeypatch, {"a.py": b"A = 1\n"})
    _task_commit(worktree)
    _owner_commit(tmp_path, "owner_feature.py", b"B = 1\n")
    app.state.update(state="WAITING_FOR_DELIVERY", delivery_artifacts_prepared=True)

    preview = app.get_delivery_preview()
    master_head = subprocess.check_output(
        ["git", "rev-parse", "master"], cwd=tmp_path, text=True
    ).strip()

    assert preview["target_commit"] == master_head
    assert preview["tracked_files"] == {"a.py": "A = 2\n"}
    app.present_delivery_preview(preview)
    assert app.confirm_delivery(preview, "merge") is True

    _owner_commit(tmp_path, "owner_after.py", b"C = 1\n")
    with pytest.raises(RuntimeError, match="changed since delivery preview"):
        app.validate_delivery_preview(preview, "merge")


def test_completed_deliver_merges_task_changes_while_preserving_target_commits_and_stable_diff_hash(
    tmp_path, monkeypatch
):
    app, worktree = _project(tmp_path, monkeypatch, {"a.py": b"A = 1\n"})
    _task_commit(worktree)
    app.state = {
        "state": "COMPLETED",
        "delivery": {"delivered": False, "report_done": True},
    }

    before_owner = delivery_preview(app)
    _owner_commit(tmp_path, "owner_feature.py", b"B = 1\n")
    after_owner = delivery_preview(app)

    assert after_owner["diff_sha256"] == before_owner["diff_sha256"]
    assert after_owner["base_head"] != before_owner["base_head"]
    assert after_owner["token"] != before_owner["token"]

    assert deliver(app) is False
    assert deliver(app, app.state["delivery"]["token"]) is True
    assert app.state["delivery"]["delivered"] is True
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "A = 2\n"
    assert (tmp_path / "owner_feature.py").read_text(encoding="utf-8") == "B = 1\n"


def test_waiting_delivery_preview_queues_repair_only_for_task_whitespace_not_owner_cleanup(
    tmp_path, monkeypatch
):
    app, worktree = _project(
        tmp_path,
        monkeypatch,
        {"a.py": b"A = 1\n", "legacy.txt": b"old   \nkeep\n"},
    )
    _task_commit(worktree, b"A = 2   \n")
    _owner_commit(tmp_path, "legacy.txt", b"keep\n")
    app.state.update(
        state="WAITING_FOR_DELIVERY",
        tasks=[{"id": "T1", "target_files": ["a.py"], "status": "completed"}],
    )

    with pytest.raises(DeliveryRepairQueued):
        app._build_delivery_preview("merge")

    assert app.state["state"] == "IMPLEMENTING"
    repairs = [
        task
        for task in app.state.get("tasks", [])
        if task["id"].startswith("FIX-DELIVERY-")
    ]
    assert len(repairs) == 1
    assert repairs[0]["target_files"] == ["a.py"]


def test_merge_base_failure_on_unrelated_history_raises_without_queuing_repair_and_blocks_deliver(
    tmp_path, monkeypatch
):
    app, worktree = _project(tmp_path, monkeypatch, {"a.py": b"A = 1\n"})
    _git(worktree, "checkout", "--orphan", "orphan-feature")
    (worktree / "a.py").write_bytes(b"A = 2\n")
    _git(worktree, "add", "a.py")
    _git(worktree, "commit", "-qm", "orphan")
    _git(worktree, "branch", "-f", "ai-feature-branch", "HEAD")
    _git(worktree, "checkout", "-q", "ai-feature-branch")
    app.state.update(
        state="WAITING_FOR_DELIVERY",
        tasks=[{"id": "T1", "target_files": ["a.py"], "status": "completed"}],
    )

    with pytest.raises(RuntimeError, match="merge-base"):
        app._build_delivery_preview("merge")
    assert not [
        task
        for task in app.state.get("tasks", [])
        if task["id"].startswith("FIX-DELIVERY-")
    ]

    app.state = {
        "state": "COMPLETED",
        "delivery": {"delivered": False, "report_done": True},
    }
    with pytest.raises(DeliveryError, match="merge-base"):
        delivery_preview(app)
    assert deliver(app) is False
    assert app.state["delivery"]["delivered"] is False


def test_use_worktree_false_delivery_previews_remain_consistent(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "config", "user.email", "offline@example.com")
    _git(tmp_path, "config", "user.name", "Offline Test")
    (tmp_path / ".gitignore").write_text(".ai-company*\nbrain.db*\n", encoding="utf-8")
    (tmp_path / "a.py").write_bytes(b"A = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "baseline")

    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.base_branch = "master"
    app.has_git = True
    app.config["use_worktree"] = False
    (tmp_path / "a.py").write_bytes(b"A = 2\n")
    app.state["state"] = "WAITING_FOR_DELIVERY"

    waiting = app._build_delivery_preview("confirm_without_merge")
    assert waiting["tracked_files"] == {"a.py": "A = 2\n"}
    assert "a.py" in waiting["diff_stat"]

    completed = delivery_preview(app)
    assert completed["target"] == "No Git merge"
    assert completed["files"] == []

    (tmp_path / "a.py").write_bytes(b"A = 2   \n")
    with pytest.raises(RuntimeError, match="diff --check"):
        app._build_delivery_preview("confirm_without_merge")
