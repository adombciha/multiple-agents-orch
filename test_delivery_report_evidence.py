from __future__ import annotations

from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator import main as cli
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


def test_waiting_for_delivery_uses_shared_baseline_for_report_memory_and_changelog(
    tmp_path, monkeypatch
):
    app, wt = _init_git_project_with_worktree(
        tmp_path,
        monkeypatch,
        {
            "app.py": b"x = 1\n",
            "shared.py": b"SHARED = 1\n",
            "owner_deleted.py": b"OLD_SHARED = True\n",
        },
    )
    (wt / "committed.py").write_text("COMMITTED = 1\n", encoding="utf-8")
    _git(wt, "add", "committed.py")
    _git(wt, "commit", "-q", "-m", "committed task work")
    (wt / "app.py").write_text("x = 2\n", encoding="utf-8")
    nested = wt / "sub dir"
    nested.mkdir()
    (nested / "café mod.py").write_text(
        "def greet():\n    return 'bonjour'\n", encoding="utf-8"
    )
    (wt / "empty.py").write_text("", encoding="utf-8")

    (tmp_path / "owner_feature.py").write_text("OWNER = True\n", encoding="utf-8")
    (tmp_path / "shared.py").write_text("SHARED = 999\n", encoding="utf-8")
    _git(tmp_path, "add", "owner_feature.py", "shared.py")
    _git(tmp_path, "rm", "-q", "owner_deleted.py")
    _git(tmp_path, "commit", "-q", "-m", "concurrent target branch changes")

    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.state.update(
        state="WAITING_FOR_DELIVERY",
        delivery_artifacts_prepared=False,
        changelog_written=False,
    )
    call_manager = Mock(return_value="summary")
    meeting_memory = Mock(return_value="memory")
    changelog = Mock(return_value="- Added café module.")
    monkeypatch.setattr(app.manager, "call_manager", call_manager)
    monkeypatch.setattr(app.assistant, "generate_meeting_memory", meeting_memory)
    monkeypatch.setattr(app.assistant, "generate_changelog", changelog)
    monkeypatch.setattr("orchestrator.roles.manager.brain.remember", Mock())
    monkeypatch.setattr(app.manager, "_review_worker_weights", Mock())
    monkeypatch.setattr(app, "create_delivery_preview", Mock())

    app.manager.step_waiting_for_delivery()

    report_prompt = call_manager.call_args[0][0]
    memory_diff_stat = meeting_memory.call_args[0][5]
    changelog_patch = changelog.call_args[0][1]

    for target_noise in (
        "owner_feature.py",
        "shared.py",
        "owner_deleted.py",
        "OWNER = True",
        "SHARED = 999",
    ):
        assert target_noise not in report_prompt
        assert target_noise not in memory_diff_stat
        assert target_noise not in changelog_patch

    assert "app.py" in report_prompt
    assert "committed.py" in report_prompt
    assert "sub dir/" in report_prompt
    assert "empty.py" in report_prompt
    assert "app.py" in memory_diff_stat
    assert "committed.py" in memory_diff_stat
    assert "+COMMITTED = 1" in changelog_patch
    assert "+x = 2" in changelog_patch
    assert "return 'bonjour'" in changelog_patch


def test_delivery_evidence_raises_when_untracked_file_diff_fails(tmp_path, monkeypatch):
    app = _setup(tmp_path, monkeypatch)
    real_run = app.run_command

    def fail_untracked(cmd, *args, **kwargs):
        if cmd[:3] == ["git", "diff", "--no-index"]:
            return 128, "fatal: permission denied"
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(app, "run_command", fail_untracked)

    with pytest.raises(RuntimeError, match="Cannot read untracked diff"):
        app.manager._inspect_delivery_state()


@pytest.mark.parametrize("stage", ["step_waiting_for_delivery", "step_completed"])
def test_delivery_steps_propagate_git_failure_without_writing_artifacts(
    tmp_path, monkeypatch, stage
):
    app = _setup(tmp_path, monkeypatch)
    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.state.update(
        state="WAITING_FOR_DELIVERY",
        delivery_artifacts_prepared=False,
        changelog_written=False,
        tasks=[],
    )
    if stage == "step_completed":
        monkeypatch.setattr("orchestrator.core.acceptance.plan_rows", lambda state: [])
    app.base_branch = "no-such-branch"

    call_manager = Mock(return_value="summary")
    meeting_memory = Mock(return_value="memory")
    changelog = Mock(return_value="- Added newmod.")
    create_preview = Mock()
    show_preview = Mock()
    merge_delivery = Mock()
    monkeypatch.setattr(app.manager, "call_manager", call_manager)
    monkeypatch.setattr(app.assistant, "generate_meeting_memory", meeting_memory)
    monkeypatch.setattr(app.assistant, "generate_changelog", changelog)
    monkeypatch.setattr(app, "create_delivery_preview", create_preview)
    monkeypatch.setattr(app.manager, "_show_delivery_preview", show_preview)
    monkeypatch.setattr(app.manager, "_merge_delivery", merge_delivery)

    with pytest.raises(RuntimeError) as exc_info:
        getattr(app.manager, stage)()

    assert "python3 orchestrator.py" not in str(exc_info.value)
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert not app.state.get("delivery_artifacts_prepared")
    assert not app.state.get("delivery", {}).get("report_done")
    assert not app.final_report_path.exists()
    assert not app.meeting_memory_path.exists()
    assert not (app.agent_workspace() / "CHANGELOG.md").exists()
    call_manager.assert_not_called()
    meeting_memory.assert_not_called()
    changelog.assert_not_called()
    create_preview.assert_not_called()
    show_preview.assert_not_called()
    merge_delivery.assert_not_called()


def test_deliver_cli_reports_git_failure_and_keeps_waiting_state(
    tmp_path, monkeypatch, capsys
):
    app = _setup(tmp_path, monkeypatch)
    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.state.update(
        state="WAITING_FOR_DELIVERY",
        delivery_artifacts_prepared=False,
        changelog_written=False,
    )
    app.base_branch = "no-such-branch"
    call_manager = Mock(return_value="summary")
    monkeypatch.setattr(app.manager, "call_manager", call_manager)

    capsys.readouterr()
    code = cli._deliver_waiting_workflow(app, None)
    out = capsys.readouterr().out

    assert code == 1
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert not app.final_report_path.exists()
    call_manager.assert_not_called()
    assert "Git delivery check failed" in out


def test_delivery_evidence_non_worktree_and_no_git_modes(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "config", "user.email", "offline@example.com")
    _git(tmp_path, "config", "user.name", "Offline Test")
    (tmp_path / ".gitignore").write_text(".ai-company*\nbrain.db*\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "baseline")

    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.config["use_worktree"] = False
    (tmp_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "newmod.py").write_text(
        "def answer():\n    return 42\n", encoding="utf-8"
    )

    stat, patch, status = app.manager._inspect_delivery_state()

    assert "app.py" in stat
    assert "+x = 2" in patch
    assert "return 42" in patch
    assert "newmod.py" in status

    app.base_branch = "no-such-branch"
    with pytest.raises(RuntimeError):
        app.manager._inspect_delivery_state()

    app.has_git = False
    assert app.manager._inspect_delivery_state() == (
        "No git repository.",
        "No git repository.",
        "",
    )


def test_delivery_evidence_skips_orchestrator_files_without_worktree(tmp_path):
    # Without a worktree and without a .gitignore entry, the run directory and the
    # company-memory database are untracked; their contents are not task changes.
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "config", "user.email", "offline@example.com")
    _git(tmp_path, "config", "user.name", "Offline Test")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.config["use_worktree"] = False
    (tmp_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "brain.db").write_text("MEMORY ROWS\n", encoding="utf-8")
    (tmp_path / "newmod.py").write_text("ANSWER = 42\n", encoding="utf-8")

    _, patch, _ = app.manager._inspect_delivery_state()

    assert "+x = 2" in patch
    assert "ANSWER = 42" in patch
    assert app.ai_dir.name not in patch
    assert "MEMORY ROWS" not in patch
