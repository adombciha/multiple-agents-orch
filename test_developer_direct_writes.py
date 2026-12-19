"""Files a Developer changes itself during its call are reverted and rejected."""

import json
import stat
from unittest.mock import Mock

import pytest

from orchestrator.core import backends, verification
from orchestrator.core.state import AgentOrchestrator, ImplementationApprovalError
from test_workflow_e2e import git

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
    monkeypatch.setattr(backends.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(
        backends, "call_codex", Mock(side_effect=RuntimeError("no real call"))
    )
    monkeypatch.setattr(
        backends, "call_ollama", Mock(side_effect=RuntimeError("no real call"))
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
