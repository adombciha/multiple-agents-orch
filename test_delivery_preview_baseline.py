import pytest

from orchestrator.core.delivery import delivery_preview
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
