"""Explicit reset backs up dirty work before removing only its owned worktree."""

import copy
import hashlib
import json
import re
import subprocess
import tarfile
from unittest.mock import Mock

import pytest

from orchestrator.cli.cli_parser import _build_parser
from orchestrator.cli.main import main
from orchestrator.cli.run_lifecycle import archive_previous_run, clear_run_state
from orchestrator.core.state import AgentOrchestrator
from tests.workflow.test_workflow_e2e import git


@pytest.fixture
def dirty_app(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("No network")),
    )
    monkeypatch.setattr(AgentOrchestrator, "get_windows_host_ip", lambda self: None)
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\nignored.bin\n")
    (tmp_path / "tracked.txt").write_text("baseline\n")
    (tmp_path / "deleted.txt").write_text("delete me\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "baseline")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.state.update(state="FAILED", tasks=[{"id": "T1", "status": "pending"}])
    app.request_path.write_text("Old request")
    app.test_results_path.write_text("Old test evidence")
    app.save_state()
    app.setup_worktree()
    wt = app.ai_dir / "worktree"
    (wt / "feature.txt").write_text("committed feature\n")
    git(wt, "add", "feature.txt")
    git(wt, "commit", "-m", "unmerged feature")
    (wt / "tracked.txt").write_text("staged version\n")
    git(wt, "add", "tracked.txt")
    (wt / "tracked.txt").write_text("working version\n")
    (wt / "deleted.txt").unlink()
    (wt / "new.bin").write_bytes(b"\x00\xffuntracked")
    (wt / "new.bin").chmod(0o755)
    (wt / "ignored.bin").write_bytes(b"ignored data")
    (wt / "link").symlink_to("new.bin")
    return app


def test_explicit_reset_backups_can_restore_commit_index_and_working_files(
    dirty_app, tmp_path
):
    app = dirty_app
    wt = app.ai_dir / "worktree"
    head = git(wt, "rev-parse", "HEAD")
    clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert app.state["state"] == "PLANNING" and app.state["tasks"] == []
    assert not wt.exists()
    assert "ai-feature-branch" not in git(tmp_path, "branch", "--list")
    (archive,) = (tmp_path / ".ai-company-archive").glob("reset-*")
    assert json.loads((archive / "manifest.json").read_text())["head"] == head.strip()
    assert (archive / "run" / "request.md").read_text() == "Old request"
    assert (archive / "run" / "test_results.txt").read_text() == "Old test evidence"
    restore = tmp_path / "restored"
    git(
        tmp_path,
        "clone",
        "-b",
        "ai-feature-branch",
        str(archive / "branch.bundle"),
        str(restore),
    )
    git(restore, "apply", "--index", str(archive / "index.patch"))
    git(restore, "apply", str(archive / "working.patch"))
    assert (restore / "feature.txt").read_text() == "committed feature\n"
    assert (restore / "tracked.txt").read_text() == "working version\n"
    assert git(restore, "show", ":tracked.txt") == "staged version"
    assert not (restore / "deleted.txt").exists()
    with tarfile.open(archive / "worktree.tar") as contents:
        assert contents.extractfile("worktree/new.bin").read() == b"\x00\xffuntracked"
        assert contents.getmember("worktree/new.bin").mode == 0o755
        assert contents.getmember("worktree/link").issym()
        assert contents.extractfile("worktree/ignored.bin").read() == b"ignored data"
        assert "worktree/.git" not in contents.getnames()
    assert (tmp_path / "tracked.txt").read_text() == "baseline\n"


def test_start_refuses_dirty_or_unmerged_worktree_before_archiving(dirty_app):
    app = dirty_app
    before = app.state_path.read_bytes()
    assert not archive_previous_run(app)
    assert not (app.workspace / ".ai-company-archive").exists()
    assert app.state_path.read_bytes() == before
    assert (app.ai_dir / "worktree" / "new.bin").exists()


def test_backup_failure_never_removes_worktree_or_changes_state(dirty_app, monkeypatch):
    app = dirty_app
    before = copy.deepcopy(app.state)
    run = app.run_command
    calls = []

    def fail_bundle(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["git", "bundle", "create"]:
            return 1, "backup failed"
        return run(cmd, **kwargs)

    monkeypatch.setattr(app, "run_command", fail_bundle)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert app.state == before
    assert not any(cmd[:3] == ["git", "worktree", "remove"] for cmd in calls)
    assert (app.ai_dir / "worktree" / "new.bin").exists()


def test_remove_failure_reuses_backup_and_preserves_state(dirty_app, monkeypatch):
    app = dirty_app
    before = copy.deepcopy(app.state)
    run = app.run_command

    def fail_remove(cmd, **kwargs):
        return (
            (1, "remove denied")
            if cmd[:3] == ["git", "worktree", "remove"]
            else run(cmd, **kwargs)
        )

    monkeypatch.setattr(app, "run_command", fail_remove)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="cleanup failed"):
            clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert app.state == before
    assert len(list((app.workspace / ".ai-company-archive").glob("reset-*"))) == 1
    assert (app.ai_dir / "worktree" / "new.bin").exists()


def test_ordinary_cleanup_never_forces_dirty_worktree(dirty_app):
    app = dirty_app
    assert app.cleanup_worktree() is False
    assert (app.ai_dir / "worktree" / "new.bin").exists()
    assert not (app.workspace / ".ai-company-archive").exists()


def test_repeated_report_archive_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(AgentOrchestrator, "get_windows_host_ip", lambda self: None)
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.state["state"] = "FAILED"
    app.save_state()
    app.request_path.write_text("Old request")
    assert archive_previous_run(app)
    assert archive_previous_run(app)
    archives = list((tmp_path / ".ai-company-archive").glob("run-*"))
    assert len(archives) == 1
    assert (archives[0] / "request.md").read_text() == "Old request"


def test_force_reset_refuses_worktree_owned_by_another_branch(dirty_app):
    app = dirty_app
    wt = app.ai_dir / "worktree"
    git(wt, "checkout", "-b", "user-branch")
    assert app.cleanup_worktree(discard=True) is False
    assert (wt / "new.bin").exists()
    assert "user-branch" in git(app.workspace, "branch", "--list")
    assert not (app.workspace / ".ai-company-archive").exists()


def test_start_refuses_clean_unmerged_commits_without_archiving(dirty_app):
    app = dirty_app
    wt = app.ai_dir / "worktree"
    git(wt, "add", ".")
    git(wt, "commit", "-m", "all changes")
    assert not archive_previous_run(app)
    assert wt.exists()
    assert not (app.workspace / ".ai-company-archive").exists()


@pytest.mark.parametrize("entry", ["gui", "cli"])
def test_reset_entry_removes_dirty_worktree_only_after_backup(
    dirty_app, monkeypatch, entry
):
    app = dirty_app
    if entry == "gui":
        from orchestrator.cli.gui_service import GuiService

        service = GuiService(app.workspace)
        result = service.reset()
        assert result["state"] == "PLANNING"
    else:
        import sys

        from orchestrator.cli import main as cli

        monkeypatch.chdir(app.workspace)
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reset"])
        cli.main()
    assert not (app.ai_dir / "worktree").exists()
    assert not app.request_path.exists()
    assert len(list((app.workspace / ".ai-company-archive").glob("reset-*"))) == 1
    assert json.loads(app.state_path.read_text())["state"] == "PLANNING"


def _assert_replanned_with_backup(app):
    state = json.loads(app.state_path.read_text())
    assert state["state"] == "PLANNING" and state["tasks"] == []
    assert app.request_path.read_text() == "Old request"
    assert not (app.ai_dir / "worktree").exists()
    assert len(list((app.workspace / ".ai-company-archive").glob("reset-*"))) == 1


def test_cli_reject_backs_up_dirty_worktree_and_keeps_request(dirty_app, monkeypatch):
    import subprocess
    import sys

    app = dirty_app
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject"])
    assert (main() or 0) == 0
    _assert_replanned_with_backup(app)
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "refs/heads/ai-feature-branch"],
        cwd=app.workspace,
        capture_output=True,
        check=False,
    )
    assert probe.returncode != 0


def test_gui_replan_from_failed_backs_up_dirty_worktree(dirty_app):
    from orchestrator.cli.gui_service import GuiService

    app = dirty_app
    result = GuiService(app.workspace).reset(keep_request=True)
    assert result["state"] == "PLANNING"
    _assert_replanned_with_backup(app)


def test_worktree_changed_during_backup_is_preserved(dirty_app, monkeypatch):
    app = dirty_app
    run = app.run_command

    def mutate_during_backup(cmd, **kwargs):
        result = run(cmd, **kwargs)
        if cmd[:3] == ["git", "bundle", "verify"]:
            (app.ai_dir / "worktree" / "tracked.txt").write_text(
                "changed during backup\n"
            )
        return result

    monkeypatch.setattr(app, "run_command", mutate_during_backup)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert (
        app.ai_dir / "worktree" / "tracked.txt"
    ).read_text() == "changed during backup\n"
    assert app.state["state"] == "FAILED"
    assert "ai-feature-branch" in git(app.workspace, "branch", "--list")


def test_start_refusal_during_a_run_names_existing_commands(dirty_app, capsys):
    dirty_app.state["state"] = "IMPLEMENTING"
    dirty_app.save_state()
    capsys.readouterr()

    assert archive_previous_run(dirty_app) is False
    out = capsys.readouterr().out

    cmds = re.findall(r"'([a-z][a-z-]*)'", out)
    assert cmds
    parser = _build_parser()
    for cmd in cmds:
        parser.parse_args([cmd])
    assert "'pause'" in out
    assert "'stop'" not in out


def test_pause_named_by_start_refusal_works_during_that_run(
    dirty_app, monkeypatch, capsys
):
    dirty_app.state["state"] = "IMPLEMENTING"
    dirty_app.save_state()
    monkeypatch.chdir(dirty_app.workspace)
    capsys.readouterr()
    assert archive_previous_run(dirty_app) is False
    assert "'pause'" in capsys.readouterr().out

    monkeypatch.setattr("sys.argv", ["orchestrator.py", "pause"])
    assert not main(), capsys.readouterr().out
    assert dirty_app.request_path.read_text() == "Old request"


def test_next_action_reject_for_failed_run_succeeds(dirty_app, monkeypatch):
    import sys

    from orchestrator.core.status import next_actions, read_snapshot

    app = dirty_app
    assert next_actions(app.state)[0]["command"] == "reject"
    command = read_snapshot(app.status_path)["next_actions"][0]["command"]
    assert command == "reject"

    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", command])
    assert (main() or 0) == 0
    _assert_replanned_with_backup(app)
    assert [a["command"] for a in read_snapshot(app.status_path)["next_actions"]] == [
        "run"
    ]


@pytest.mark.parametrize(
    "state_overrides",
    [
        {"state": "IMPLEMENTING"},
        {
            "state": "WAITING_FOR_OWNER",
            "human_review_source": "Reviewer",
            "human_review_kind": "review",
            "resume_state": "IMPLEMENTING",
        },
        {"state": "WAITING_FOR_DELIVERY"},
    ],
    ids=["implementing", "waiting-for-owner", "waiting-for-delivery"],
)
def test_cli_reject_from_mid_run_states_backs_up_dirty_worktree(
    dirty_app, monkeypatch, state_overrides
):
    import sys

    app = dirty_app
    app.state.update(state_overrides)
    app.save_state()

    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject"])
    assert (main() or 0) == 0

    _assert_replanned_with_backup(app)
    assert "ai-feature-branch" not in git(app.workspace, "branch", "--list")
    (archive,) = (app.workspace / ".ai-company-archive").glob("reset-*")
    assert (archive / "run" / "request.md").read_text() == "Old request"
    assert (archive / "run" / "test_results.txt").read_text() == "Old test evidence"


def test_cli_reject_failure_preserves_state_request_and_dirty_worktree(
    dirty_app, monkeypatch, capsys
):
    import sys

    app = dirty_app
    wt = app.ai_dir / "worktree"
    git(wt, "checkout", "-b", "user-branch")
    before_state = app.state_path.read_bytes()
    run_workflow = Mock(side_effect=AssertionError("must not run on failed reject"))
    monkeypatch.setattr("orchestrator.cli.main.run_workflow", run_workflow)
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject", "--run"])

    assert main() == 1
    output = capsys.readouterr()
    assert "Traceback" not in output.out + output.err
    assert "cleanup failed" in output.out + output.err
    assert app.state_path.read_bytes() == before_state
    assert app.request_path.read_text() == "Old request"
    assert (wt / "new.bin").exists()
    assert "user-branch" in git(app.workspace, "branch", "--list")
    assert not (app.workspace / ".ai-company-archive").exists()
    run_workflow.assert_not_called()


def test_cli_reject_with_run_flag_cleans_dirty_worktree_then_starts_workflow(
    dirty_app, monkeypatch
):
    import sys

    app = dirty_app
    seen = {}

    def fake_run_workflow(orch):
        seen["state"] = orch.state["state"]
        seen["tasks"] = list(orch.state["tasks"])
        seen["request"] = orch.request_path.read_text()

    monkeypatch.setattr("orchestrator.cli.main.run_workflow", fake_run_workflow)
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject", "--run"])

    assert (main() or 0) == 0
    _assert_replanned_with_backup(app)
    assert seen == {"state": "PLANNING", "tasks": [], "request": "Old request"}


def test_http_reject_backs_up_dirty_worktree_and_preserves_state_on_failure(
    dirty_app, monkeypatch
):
    from orchestrator.cli.gui_service import GuiService
    from tests.cli.test_gui import post_action

    app = dirty_app
    app.state["state"] = "IMPLEMENTING"
    app.save_state()
    service = GuiService(app.workspace)

    code, body = post_action(service, "/api/reject")
    assert code == 409
    assert "failed" in body["error"].lower()
    assert (app.ai_dir / "worktree" / "new.bin").exists()
    assert not (app.workspace / ".ai-company-archive").exists()

    app.state["state"] = "FAILED"
    app.save_state()
    before_state = app.state_path.read_bytes()
    orig_run = service.orchestrator.run_command

    def fail_bundle(cmd, **kwargs):
        if cmd[:3] == ["git", "bundle", "create"]:
            return 1, "bundle denied"
        return orig_run(cmd, **kwargs)

    monkeypatch.setattr(service.orchestrator, "run_command", fail_bundle)
    code, body = post_action(service, "/api/reject")
    assert code == 409
    assert "cleanup failed" in body["error"].lower()
    assert app.state_path.read_bytes() == before_state
    assert app.request_path.read_text() == "Old request"
    assert (app.ai_dir / "worktree" / "new.bin").exists()
    assert "ai-feature-branch" in git(app.workspace, "branch", "--list")

    monkeypatch.setattr(service.orchestrator, "run_command", orig_run)
    code, response = post_action(service, "/api/reject")
    assert code == 200
    assert response["state"] == "PLANNING"
    _assert_replanned_with_backup(app)
    assert "ai-feature-branch" not in git(app.workspace, "branch", "--list")


def test_cli_reject_without_worktree_mode_keeps_request_and_refuses_orphan_dir(
    tmp_path, no_git, monkeypatch, capsys
):
    import sys

    from tests.helpers.ai_company import write_ai_company

    write_ai_company(
        tmp_path,
        config_overrides={"use_worktree": False},
        state_overrides={
            "state": "FAILED",
            "tasks": [{"id": "T1", "status": "pending"}],
        },
    )
    ai_dir = tmp_path / ".ai-company"
    (ai_dir / "request.md").write_text("Old request", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject"])
    assert (main() or 0) == 0
    state = json.loads((ai_dir / "state.json").read_text(encoding="utf-8"))
    assert state["state"] == "PLANNING" and state["tasks"] == []
    assert (ai_dir / "request.md").read_text(encoding="utf-8") == "Old request"
    assert not (tmp_path / ".ai-company-archive").exists()

    write_ai_company_state = {**state, "state": "FAILED", "tasks": [{"id": "T2"}]}
    (ai_dir / "state.json").write_text(
        json.dumps(write_ai_company_state), encoding="utf-8"
    )
    orphan = ai_dir / "worktree"
    orphan.mkdir()
    (orphan / "untracked.txt").write_text("keep me", encoding="utf-8")

    assert main() == 1
    output = capsys.readouterr()
    assert "Traceback" not in output.out + output.err
    assert (
        json.loads((ai_dir / "state.json").read_text(encoding="utf-8"))["state"]
        == "FAILED"
    )
    assert (ai_dir / "request.md").read_text(encoding="utf-8") == "Old request"
    assert (orphan / "untracked.txt").read_text(encoding="utf-8") == "keep me"


def _stage_latin1(app):
    wt = app.ai_dir / "worktree"
    staged = "caf\xe9 staged\n".encode("latin-1")
    working = "caf\xe9 working\n".encode("latin-1")
    (wt / "tracked.txt").write_bytes(staged)
    git(wt, "add", "tracked.txt")
    (wt / "tracked.txt").write_bytes(working)
    return staged, working


def test_reset_backup_patches_restore_non_utf8_staged_and_working_bytes(
    dirty_app, tmp_path
):
    app = dirty_app
    staged, working = _stage_latin1(app)
    clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    (archive,) = (tmp_path / ".ai-company-archive").glob("reset-*")
    for name in ("index.patch", "working.patch"):
        assert b"\xef\xbf\xbd" not in (archive / name).read_bytes()
    restore = tmp_path / "restored"
    git(
        tmp_path,
        "clone",
        "-b",
        "ai-feature-branch",
        str(archive / "branch.bundle"),
        str(restore),
    )
    git(restore, "apply", "--cached", str(archive / "index.patch"))
    shown = subprocess.run(
        ["git", "show", ":tracked.txt"], cwd=restore, capture_output=True, check=True
    )
    assert shown.stdout == staged
    git(restore, "checkout", "--", "tracked.txt")
    git(restore, "apply", str(archive / "working.patch"))
    assert (restore / "tracked.txt").read_bytes() == working


def test_reset_backup_manifest_patch_hashes_match_file_bytes(dirty_app, tmp_path):
    app = dirty_app
    _stage_latin1(app)
    clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    (archive,) = (tmp_path / ".ai-company-archive").glob("reset-*")
    manifest = json.loads((archive / "manifest.json").read_text())
    for name in ("index.patch", "working.patch"):
        data = (archive / name).read_bytes()
        assert manifest["patches"][name] == hashlib.sha256(data).hexdigest()
    assert b"caf\xe9 staged" in (archive / "index.patch").read_bytes()


def _assert_diff_failure_preserves(app, tmp_path):
    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert app.state["state"] == "FAILED"
    assert (app.ai_dir / "worktree" / "new.bin").exists()
    assert "ai-feature-branch" in git(tmp_path, "branch", "--list")


def test_reset_backup_diff_failure_preserves_worktree(dirty_app, tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("diff failed")

    monkeypatch.setattr(AgentOrchestrator, "_checked_git_bytes", boom)
    _assert_diff_failure_preserves(dirty_app, tmp_path)


def test_reset_backup_nonzero_git_diff_becomes_runtime_error(
    dirty_app, tmp_path, monkeypatch
):
    real = subprocess.run

    def fake(args, *a, **kw):
        if args[:2] == ["git", "diff"]:
            return subprocess.CompletedProcess(args, 128, b"", b"fatal: boom")
        return real(args, *a, **kw)

    monkeypatch.setattr("orchestrator.core.state.subprocess.run", fake)
    _assert_diff_failure_preserves(dirty_app, tmp_path)


def test_gui_replan_restores_big5_staged_file_with_empty_working_patch(
    dirty_app, tmp_path
):
    from orchestrator.cli.gui_service import GuiService

    app = dirty_app
    wt = app.ai_dir / "worktree"
    git(wt, "checkout", "--", "deleted.txt")
    git(wt, "add", "tracked.txt")
    git(wt, "commit", "-m", "clean baseline before big5")
    big5_bytes = "功許蓋測試\r\n".encode("big5")
    (wt / "big5.txt").write_bytes(big5_bytes)
    git(wt, "add", "big5.txt")

    result = GuiService(app.workspace).reset(keep_request=True)
    assert result["state"] == "PLANNING"
    assert app.request_path.read_text(encoding="utf-8") == "Old request"

    (archive,) = (tmp_path / ".ai-company-archive").glob("reset-*")
    manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    assert (archive / "working.patch").read_bytes() == b""
    assert manifest["patches"]["working.patch"] == hashlib.sha256(b"").hexdigest()
    index_bytes = (archive / "index.patch").read_bytes()
    assert manifest["patches"]["index.patch"] == hashlib.sha256(index_bytes).hexdigest()

    restore = tmp_path / "restored_big5_staged"
    git(
        tmp_path,
        "clone",
        "-b",
        "ai-feature-branch",
        str(archive / "branch.bundle"),
        str(restore),
    )
    subprocess.run(
        ["git", "apply", "--index", str(archive / "index.patch")],
        cwd=restore,
        capture_output=True,
        check=True,
    )
    shown = subprocess.run(
        ["git", "show", ":big5.txt"], cwd=restore, capture_output=True, check=True
    )
    assert shown.stdout == big5_bytes
    assert (restore / "big5.txt").read_bytes() == big5_bytes


def test_cli_reset_restores_big5_working_changes_with_empty_index_patch(
    dirty_app, tmp_path, monkeypatch
):
    import sys

    app = dirty_app
    wt = app.ai_dir / "worktree"
    git(wt, "reset", "HEAD", "--", "tracked.txt")
    big5_bytes = "繁體中文\n無換行".encode("big5")
    (wt / "tracked.txt").write_bytes(big5_bytes)

    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reset"])
    assert (main() or 0) == 0

    (archive,) = (tmp_path / ".ai-company-archive").glob("reset-*")
    manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    assert (archive / "index.patch").read_bytes() == b""
    assert manifest["patches"]["index.patch"] == hashlib.sha256(b"").hexdigest()
    working_bytes = (archive / "working.patch").read_bytes()
    assert (
        manifest["patches"]["working.patch"]
        == hashlib.sha256(working_bytes).hexdigest()
    )

    restore = tmp_path / "restored_big5_working"
    git(
        tmp_path,
        "clone",
        "-b",
        "ai-feature-branch",
        str(archive / "branch.bundle"),
        str(restore),
    )
    subprocess.run(
        ["git", "apply", str(archive / "working.patch")],
        cwd=restore,
        capture_output=True,
        check=True,
    )
    assert (restore / "tracked.txt").read_bytes() == big5_bytes
    assert not (restore / "deleted.txt").exists()


def test_retry_after_remove_failure_reuses_non_utf8_backup_and_detects_tampering(
    dirty_app, tmp_path, monkeypatch
):
    app = dirty_app
    _stage_latin1(app)
    orig_run = app.run_command

    def fail_remove(cmd, **kwargs):
        if cmd[:3] == ["git", "worktree", "remove"]:
            return 1, "remove denied"
        return orig_run(cmd, **kwargs)

    monkeypatch.setattr(app, "run_command", fail_remove)
    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")

    (archive,) = (tmp_path / ".ai-company-archive").glob("reset-*")
    original_index = (archive / "index.patch").read_bytes()

    monkeypatch.setattr(app, "run_command", orig_run)
    (archive / "index.patch").write_bytes(b"corrupted")
    with pytest.raises(RuntimeError, match="cleanup failed"):
        clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert (app.ai_dir / "worktree" / "new.bin").exists()

    (archive / "index.patch").write_bytes(original_index)
    clear_run_state(app, "PLANNING", discard_worktree=True, reason="reset")
    assert len(list((tmp_path / ".ai-company-archive").glob("reset-*"))) == 1
    assert not (app.ai_dir / "worktree").exists()


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired(["git", "diff"], 1800),
        FileNotFoundError("git"),
    ],
    ids=["timeout", "missing-git"],
)
def test_reset_backup_diff_timeout_and_missing_git_preserve_worktree(
    dirty_app, tmp_path, monkeypatch, error
):
    real = subprocess.run

    def fake(args, *a, **kw):
        if args[:2] == ["git", "diff"]:
            raise error
        return real(args, *a, **kw)

    monkeypatch.setattr("orchestrator.core.state.subprocess.run", fake)
    _assert_diff_failure_preserves(dirty_app, tmp_path)


def test_cli_reject_with_non_utf8_git_diff_stderr_exits_cleanly_and_preserves_worktree(
    dirty_app, tmp_path, monkeypatch, capsys
):
    import sys

    app = dirty_app
    before_state = app.state_path.read_bytes()
    real = subprocess.run

    def fake(args, *a, **kw):
        if args[:2] == ["git", "diff"]:
            return subprocess.CompletedProcess(
                args, 128, b"", b"fatal: invalid utf8 \xff\xfe\n"
            )
        return real(args, *a, **kw)

    monkeypatch.setattr("orchestrator.core.state.subprocess.run", fake)
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "reject"])

    assert main() == 1
    output = capsys.readouterr()
    combined = output.out + output.err
    assert "Traceback" not in combined
    assert "cleanup failed" in combined
    assert app.state_path.read_bytes() == before_state
    assert app.request_path.read_text(encoding="utf-8") == "Old request"
    assert (app.ai_dir / "worktree" / "new.bin").exists()
    assert "ai-feature-branch" in git(tmp_path, "branch", "--list")
