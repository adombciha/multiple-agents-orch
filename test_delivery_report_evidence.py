from __future__ import annotations

from unittest.mock import Mock

import pytest

from test_run_command_encoding import _git, _init_git_project_with_worktree


def _setup(tmp_path, monkeypatch):
    app, wt = _init_git_project_with_worktree(
        tmp_path, monkeypatch, {"app.py": b"x = 1\n"}
    )
    (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
    (wt / "newmod.py").write_text("def answer():\n    return 42\n", encoding="utf-8")
    (tmp_path / "owner_feature.py").write_text("OWNER = True\n", encoding="utf-8")
    _git(tmp_path, "add", "owner_feature.py")
    _git(tmp_path, "commit", "-q", "-m", "owner work on master")
    return app


def test_delivery_evidence_ignores_target_branch_commits(tmp_path, monkeypatch):
    app = _setup(tmp_path, monkeypatch)

    stat, patch, _ = app.manager._inspect_delivery_state()

    assert "owner_feature.py" not in stat
    assert "owner_feature.py" not in patch
    assert "OWNER = True" not in patch
    assert "+x = 2" in patch


def test_delivery_evidence_includes_untracked_new_files(tmp_path, monkeypatch):
    app = _setup(tmp_path, monkeypatch)

    _, patch, status = app.manager._inspect_delivery_state()

    assert "return 42" in patch
    assert "newmod.py" in status


def test_delivery_evidence_raises_when_git_fails(tmp_path, monkeypatch):
    app = _setup(tmp_path, monkeypatch)
    app.base_branch = "no-such-branch"

    with pytest.raises(RuntimeError):
        app.manager._inspect_delivery_state()


def test_completed_report_changelog_uses_shared_baseline_evidence(
    tmp_path, monkeypatch
):
    app = _setup(tmp_path, monkeypatch)
    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.state["tasks"] = []
    monkeypatch.setattr("orchestrator.core.acceptance.plan_rows", lambda state: [])
    call_manager = Mock(return_value="summary")
    changelog = Mock(return_value="- Added newmod.")
    monkeypatch.setattr(app.manager, "call_manager", call_manager)
    monkeypatch.setattr(
        app.assistant, "generate_meeting_memory", Mock(return_value="memory")
    )
    monkeypatch.setattr(app.assistant, "generate_changelog", changelog)
    monkeypatch.setattr("orchestrator.roles.manager.brain.remember", Mock())
    monkeypatch.setattr(app.manager, "_review_worker_weights", Mock())
    monkeypatch.setattr(app.manager, "_show_delivery_preview", Mock())
    monkeypatch.setattr(app.manager, "_merge_delivery", Mock())

    app.manager.step_completed()

    patch = changelog.call_args[0][1]
    assert "return 42" in patch
    assert "OWNER = True" not in patch
    assert "owner_feature.py" not in call_manager.call_args[0][0]
