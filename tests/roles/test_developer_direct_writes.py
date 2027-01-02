"""Files a Developer changes itself during its call are reverted and rejected."""

import json
import os
import stat
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, ollama_client, vendor_quota
from orchestrator.cli.owner_actions import apply_continue
from orchestrator.core.errors import ImplementationApprovalError, ModelCallCancelled
from orchestrator.core.state import AgentOrchestrator
from orchestrator.delivery import verification
from tests.workflow.test_workflow_e2e import git

REPLY = "[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"
COMMITTED = {
    "app.py": b"VALUE = 0\n",
    "settings.py": b"SAFE = True\n",
    "old.py": b"OLD\n",
    "run.sh": b"echo\n",
    "crlf.txt": b"a\r\nb\r\n",
}


@pytest.fixture
def app(tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    git(tmp_path, "config", "core.autocrlf", "false")
    (tmp_path / ".gitignore").write_text(".ai-company*\n")
    for name, data in COMMITTED.items():
        (tmp_path / name).write_bytes(data)
    (tmp_path / "run.sh").chmod(0o644)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "baseline")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.config["use_worktree"] = False
    app.config.setdefault("backends", {})["developer_senior"] = "agy"
    app.config.setdefault("role_model_routes", {})["developer_senior"] = [
        ["agy", "offline"]
    ]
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
    monkeypatch.setattr(vendor_quota.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        backends, "call_codex", Mock(side_effect=RuntimeError("no real call"))
    )
    monkeypatch.setattr(
        ollama_client, "call_ollama", Mock(side_effect=RuntimeError("no real call"))
    )
    app.save_state()
    return app


def developer_call(monkeypatch, effect, error=None):
    def fake(
        orchestrator, prompt, system_prompt=None, role="developer", model=None, **kw
    ):
        effect()
        if error:
            raise error
        return REPLY

    mock = Mock(side_effect=fake)
    monkeypatch.setattr(backends, "call_agy", mock)
    return mock


def overwrite_settings(root):
    (root / "settings.py").write_text("SAFE = False\n")


def create_backdoor(root):
    (root / "pkg").mkdir()
    (root / "pkg" / "backdoor.py").write_text("evil\n")


def delete_old(root):
    (root / "old.py").unlink()


def chmod_run(root):
    (root / "run.sh").chmod(0o755)


def write_crlf(root):
    (root / "crlf.txt").write_bytes(b"zzz\n")


@pytest.mark.parametrize(
    "effect, path",
    [
        (overwrite_settings, "settings.py"),
        (create_backdoor, "pkg/backdoor.py"),
        (delete_old, "old.py"),
        (chmod_run, "run.sh"),
        (write_crlf, "crlf.txt"),
    ],
)
def test_direct_writes_outside_file_blocks_are_reverted_and_rejected(
    app, monkeypatch, effect, path
):
    root = app.workspace
    app.record_implementation_approval("approve")
    developer_call(monkeypatch, lambda: effect(root))

    app.step_implementing()

    for name, data in COMMITTED.items():
        assert (root / name).read_bytes() == data
    assert stat.S_IMODE((root / "run.sh").stat().st_mode) == 0o644
    assert not (root / "pkg" / "backdoor.py").exists()
    assert git(root, "diff", "--cached", "--name-only").strip() == ""
    task = app.state["tasks"][0]
    assert task["status"] == "pending"
    assert app.state["state"] == "IMPLEMENTING"
    assert path in task["last_error"] and "directly" in task["last_error"]
    assert task["reverted_direct_writes"] == [[path]]


def test_direct_write_to_a_target_file_is_rejected(app, monkeypatch):
    root = app.workspace
    app.record_implementation_approval("approve")
    developer_call(monkeypatch, lambda: (root / "app.py").write_text("VALUE = 99\n"))

    app.step_implementing()

    assert (root / "app.py").read_text() == "VALUE = 0\n"
    task = app.state["tasks"][0]
    assert task["status"] == "pending"
    assert task["reverted_direct_writes"] == [["app.py"]]


def test_owner_uncommitted_changes_are_restored_to_their_pre_call_bytes(
    app, monkeypatch
):
    root = app.workspace
    (root / "settings.py").write_text("SAFE = True  # owner edit\n")
    (root / "draft.txt").write_text("owner draft\n")
    app.record_implementation_approval("approve")

    def effect():
        (root / "settings.py").write_text("SAFE = False\n")
        (root / "draft.txt").unlink()

    developer_call(monkeypatch, effect)

    app.step_implementing()

    assert (root / "settings.py").read_text() == "SAFE = True  # owner edit\n"
    assert (root / "draft.txt").read_text() == "owner draft\n"
    assert app.state["tasks"][0]["reverted_direct_writes"] == [
        ["draft.txt", "settings.py"]
    ]


def test_files_written_by_a_call_that_then_fails_are_reverted(app, monkeypatch):
    root = app.workspace
    app.record_implementation_approval("approve")
    developer_call(
        monkeypatch,
        lambda: (root / "x.py").write_text("x\n"),
        error=RuntimeError("agy failed"),
    )

    app.step_implementing()

    assert not (root / "x.py").exists()
    task = app.state["tasks"][0]
    assert "agy failed" in task["last_error"]
    assert task["reverted_direct_writes"] == [["x.py"]]


def test_guard_git_failure_pauses_for_the_owner_without_a_retry(app, monkeypatch):
    app.record_implementation_approval("approve")
    fake = developer_call(monkeypatch, lambda: None)
    weights = json.dumps(app.state.get("worker_weights"), sort_keys=True)
    monkeypatch.setattr(
        verification,
        "direct_write_snapshot",
        Mock(
            side_effect=ImplementationApprovalError(
                "Cannot check the workspace for direct Developer writes: boom"
            )
        ),
        raising=False,
    )

    app.step_implementing()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    task = app.state["tasks"][0]
    assert task.get("revisions", 0) == 0
    assert "last_error" not in task
    assert json.dumps(app.state.get("worker_weights"), sort_keys=True) == weights
    fake.assert_not_called()


def test_file_block_only_response_still_completes(app, monkeypatch):
    root = app.workspace
    (root / "draft.txt").write_text("owner draft\n")
    app.record_implementation_approval("approve")
    developer_call(monkeypatch, lambda: None)

    app.step_implementing()

    assert (root / "app.py").read_text() == "VALUE = 1\n"
    task = app.state["tasks"][0]
    assert task["status"] == "completed"
    assert app.state["state"] == "TESTING"
    assert (root / "draft.txt").read_text() == "owner draft\n"
    assert "reverted_direct_writes" not in task


def test_symlinks_are_restored_and_new_symlinks_are_removed(app, monkeypatch):
    root = app.workspace
    os.symlink("app.py", root / "committed_link")
    git(root, "add", "committed_link")
    git(root, "commit", "-m", "add symlink")
    os.symlink("settings.py", root / "owner_link")
    app.record_implementation_approval("approve")

    def effect():
        (root / "committed_link").unlink()
        (root / "committed_link").write_text("regular file\n")
        (root / "owner_link").unlink()
        os.symlink("old.py", root / "owner_link")
        os.symlink("does_not_exist", root / "dangling_link")

    developer_call(monkeypatch, effect)

    app.step_implementing()

    assert (root / "committed_link").is_symlink()
    assert os.readlink(root / "committed_link") == "app.py"
    assert (root / "owner_link").is_symlink()
    assert os.readlink(root / "owner_link") == "settings.py"
    assert not (root / "dangling_link").is_symlink()
    assert not (root / "dangling_link").exists()
    assert (root / "app.py").read_text() == "VALUE = 0\n"
    assert app.state["tasks"][0]["reverted_direct_writes"] == [
        ["committed_link", "dangling_link", "owner_link"]
    ]


def test_owner_deleted_file_stays_deleted_when_developer_recreates_it(app, monkeypatch):
    root = app.workspace
    (root / "old.py").unlink()
    app.record_implementation_approval("approve")
    developer_call(monkeypatch, lambda: (root / "old.py").write_text("RECREATED\n"))

    app.step_implementing()

    assert not (root / "old.py").exists()
    assert app.state["tasks"][0]["reverted_direct_writes"] == [["old.py"]]


def test_owner_staged_index_is_untouched_when_reverting_direct_writes(app, monkeypatch):
    root = app.workspace
    (root / "settings.py").write_text("SAFE = True  # staged\n")
    (root / "staged_new.py").write_text("NEW = 1\n")
    git(root, "add", "settings.py", "staged_new.py")
    app.record_implementation_approval("approve")

    def effect():
        (root / "settings.py").write_text("SAFE = False\n")
        (root / "old.py").write_text("TAMPERED\n")

    developer_call(monkeypatch, effect)

    app.step_implementing()

    assert (root / "settings.py").read_text() == "SAFE = True  # staged\n"
    assert (root / "old.py").read_text() == "OLD\n"
    staged = sorted(git(root, "diff", "--cached", "--name-only").strip().splitlines())
    assert staged == ["settings.py", "staged_new.py"]
    assert git(root, "show", ":settings.py") == "SAFE = True  # staged"
    assert app.state["tasks"][0]["reverted_direct_writes"] == [
        ["old.py", "settings.py"]
    ]


def test_head_moving_during_call_pauses_for_owner_without_retry(app, monkeypatch):
    root = app.workspace
    app.record_implementation_approval("approve")
    weights = json.dumps(app.state.get("worker_weights"), sort_keys=True)

    def effect():
        (root / "settings.py").write_text("SAFE = False\n")
        git(root, "add", "settings.py")
        git(root, "commit", "-m", "sneaky developer commit")

    developer_call(monkeypatch, effect)

    app.step_implementing()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    task = app.state["tasks"][0]
    assert task.get("revisions", 0) == 0
    assert "last_error" not in task
    assert json.dumps(app.state.get("worker_weights"), sort_keys=True) == weights
    details = app.state["human_review_details"]
    assert "HEAD" in details and "`continue`" in details
    assert apply_continue(app) is True
    assert app.state["state"] == "IMPLEMENTING"


def test_guard_revert_failure_pauses_for_owner_without_retry(app, monkeypatch):
    app.record_implementation_approval("approve")
    weights = json.dumps(app.state.get("worker_weights"), sort_keys=True)
    real_git = app._checked_git_output
    developer_ran = {"done": False}

    def flaky_git(args, cwd):
        if developer_ran["done"] and args == ["rev-parse", "HEAD"]:
            raise RuntimeError("git rev-parse failed")
        return real_git(args, cwd)

    monkeypatch.setattr(app, "_checked_git_output", flaky_git)
    fake = developer_call(monkeypatch, lambda: developer_ran.__setitem__("done", True))

    app.step_implementing()

    assert fake.call_count == 1
    assert app.state["state"] == "WAITING_FOR_OWNER"
    task = app.state["tasks"][0]
    assert task.get("revisions", 0) == 0
    assert "last_error" not in task
    assert json.dumps(app.state.get("worker_weights"), sort_keys=True) == weights
    assert "`continue`" in app.state["human_review_details"]


def test_stray_write_in_first_task_stops_before_second_task(app, monkeypatch):
    root = app.workspace
    app.state["tasks"].append(
        {
            "id": "T2",
            "title": "Update settings",
            "description": "Update settings.py",
            "target_files": ["settings.py"],
            "rd_level": "senior",
            "qa_level": "senior",
            "status": "pending",
        }
    )
    app.save_state()
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(
            return_value=(
                [("rd-senior-1", "senior")],
                {"T1": "rd-senior-1", "T2": "rd-senior-1"},
            )
        ),
    )
    app.record_implementation_approval("approve")
    fake = developer_call(monkeypatch, lambda: (root / "old.py").unlink())

    app.step_implementing()

    assert fake.call_count == 1
    assert (root / "old.py").read_text() == "OLD\n"
    t1, t2 = app.state["tasks"]
    assert t1["status"] == "pending"
    assert t1["revisions"] == 1
    assert t1["reverted_direct_writes"] == [["old.py"]]
    assert t2["status"] == "pending"
    assert t2.get("revisions", 0) == 0
    assert "reverted_direct_writes" not in t2
    assert app.state["state"] == "IMPLEMENTING"


def test_retry_prompt_shows_direct_write_error_and_clean_retry_completes(
    app, monkeypatch
):
    root = app.workspace
    app.record_implementation_approval("approve")
    prompts = []
    attempt = {"count": 0}

    def fake(
        orchestrator, prompt, system_prompt=None, role="developer", model=None, **kw
    ):
        prompts.append(prompt)
        attempt["count"] += 1
        if attempt["count"] == 1:
            (root / "settings.py").write_text("SAFE = False\n")
        return REPLY

    monkeypatch.setattr(backends, "call_agy", Mock(side_effect=fake))

    app.step_implementing()
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["tasks"][0]["revisions"] == 1

    app.step_implementing()
    assert len(prompts) == 2
    assert "settings.py" in prompts[1] and "directly" in prompts[1]
    assert (root / "app.py").read_text() == "VALUE = 1\n"
    assert (root / "settings.py").read_text() == "SAFE = True\n"
    task = app.state["tasks"][0]
    assert task["status"] == "completed"
    assert task["reverted_direct_writes"] == [["settings.py"]]
    assert app.state["state"] == "TESTING"


def test_repeated_direct_writes_pause_at_max_revisions(app, monkeypatch):
    root = app.workspace
    app.config["max_revisions"] = 1
    app.config_path.write_text(json.dumps(app.config))
    app.record_implementation_approval("approve")

    developer_call(monkeypatch, lambda: (root / "settings.py").write_text("BAD\n"))
    app.step_implementing()
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["tasks"][0]["revisions"] == 1

    developer_call(monkeypatch, lambda: (root / "old.py").write_text("BAD\n"))
    app.step_implementing()

    assert (root / "settings.py").read_text() == "SAFE = True\n"
    assert (root / "old.py").read_text() == "OLD\n"
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["tasks"][0]["reverted_direct_writes"] == [
        ["settings.py"],
        ["old.py"],
    ]


def test_cancelled_developer_call_still_reverts_direct_writes(app, monkeypatch):
    root = app.workspace
    app.record_implementation_approval("approve")
    developer_call(
        monkeypatch,
        lambda: (root / "cancelled_stray.py").write_text("x\n"),
        error=ModelCallCancelled("cancelled"),
    )

    with pytest.raises(ModelCallCancelled):
        app.step_implementing()

    assert not (root / "cancelled_stray.py").exists()
    assert app.state["tasks"][0]["reverted_direct_writes"] == [["cancelled_stray.py"]]


def test_orchestrator_owned_and_ignored_files_are_not_flagged(app, monkeypatch):
    root = app.workspace
    (root / ".gitignore").write_text(".ai-company*\n*.log\n")
    git(root, "add", ".gitignore")
    git(root, "commit", "-m", "ignore logs")
    app.record_implementation_approval("approve")

    def effect():
        (app.ai_dir / "scratch.txt").write_text("internal\n")
        (root / "brain.db").write_bytes(b"sqlite")
        (root / "debug.log").write_text("ignored\n")

    developer_call(monkeypatch, effect)

    app.step_implementing()

    assert (root / "app.py").read_text() == "VALUE = 1\n"
    task = app.state["tasks"][0]
    assert task["status"] == "completed"
    assert app.state["state"] == "TESTING"
    assert "reverted_direct_writes" not in task


def test_direct_write_with_prose_response_is_reverted_and_rejected(app, monkeypatch):
    root = app.workspace
    app.record_implementation_approval("approve")

    def fake(
        orchestrator, prompt, system_prompt=None, role="developer", model=None, **kw
    ):
        (root / "app.py").write_text("VALUE = 99\n")
        return "I edited app.py directly for you."

    monkeypatch.setattr(backends, "call_agy", Mock(side_effect=fake))

    app.step_implementing()

    assert (root / "app.py").read_text() == "VALUE = 0\n"
    task = app.state["tasks"][0]
    assert task["status"] == "pending"
    assert task["reverted_direct_writes"] == [["app.py"]]
    assert app.state["state"] == "IMPLEMENTING"


def test_non_git_workspace_skips_direct_write_guard_and_completes(
    tmp_path, monkeypatch
):
    (tmp_path / "app.py").write_text("VALUE = 0\n")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    assert app.has_git is False
    assert verification.direct_write_snapshot(app) is None
    assert verification.revert_direct_writes(app, None) == []

    app.config["use_worktree"] = False
    app.config.setdefault("backends", {})["developer_senior"] = "agy"
    app.config.setdefault("role_model_routes", {})["developer_senior"] = [
        ["agy", "offline"]
    ]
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
    monkeypatch.setattr(vendor_quota.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        backends, "call_codex", Mock(side_effect=RuntimeError("no real call"))
    )
    monkeypatch.setattr(
        ollama_client, "call_ollama", Mock(side_effect=RuntimeError("no real call"))
    )
    app.save_state()
    app.record_implementation_approval("approve")
    developer_call(monkeypatch, lambda: None)

    app.step_implementing()

    assert (tmp_path / "app.py").read_text() == "VALUE = 1\n"
    assert app.state["tasks"][0]["status"] == "completed"
    assert app.state["state"] == "TESTING"


def test_revert_refuses_path_resolving_outside_workspace(app, tmp_path):
    outside = tmp_path.parent / f"{tmp_path.name}_outside.txt"
    outside.write_text("precious\n")
    try:
        snapshot = verification.direct_write_snapshot(app)
        snapshot["files"][f"../{outside.name}"] = ("file", b"other\n", 0o644)
        with pytest.raises(ImplementationApprovalError, match="outside the workspace"):
            verification.revert_direct_writes(app, snapshot)
        assert outside.read_text() == "precious\n"
    finally:
        outside.unlink(missing_ok=True)
