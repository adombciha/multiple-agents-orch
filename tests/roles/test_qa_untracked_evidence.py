import json
import shlex
import sys
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.backends import model_calls, vendor_quota
from orchestrator.cli.owner_actions import apply_continue
from tests.backends.test_run_command_encoding import (
    _git,
    _init_git_project_with_worktree,
)

REQUEST = "Add newmod.py that returns 42."


def _qa_json(status, findings):
    return json.dumps(
        {
            "status": status,
            "summary": "done",
            "findings": findings,
            "dependency_install_needed": None,
            "test_command_suggestion": None,
        }
    )


def _setup(tmp_path, monkeypatch, response):
    app, worktree = _init_git_project_with_worktree(
        tmp_path, monkeypatch, {"app.py": b"x = 1\n"}
    )
    app.request_path.write_text(REQUEST, encoding="utf-8")
    app.requirements_path.write_text(REQUEST, encoding="utf-8")
    app.plan_path.write_text("Add newmod.py.", encoding="utf-8")
    app.config["test_command"] = f"{shlex.quote(sys.executable)} -c pass"
    app.state.update(
        state="TESTING",
        tasks=[
            {
                "id": "T1",
                "description": "Add newmod.py",
                "status": "completed",
                "target_files": ["newmod.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    (worktree / "newmod.py").write_text(
        "def answer():\n    return 41\n", encoding="utf-8"
    )
    prompts = []

    def call_agent(role, prompt, *args, **kwargs):
        prompts.append(prompt)
        return response

    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "call_agent", call_agent)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.roles.qa.scoring.record_event", Mock())
    return app, worktree, prompts


def test_qa_prompt_includes_untracked_new_target_file(tmp_path, monkeypatch):
    app, worktree, prompts = _setup(tmp_path, monkeypatch, _qa_json("PASSED", []))
    (worktree / "scratch_notes.txt").write_text("UNRELATED_MARKER\n", encoding="utf-8")

    app.step_testing()

    assert "return 41" in prompts[0]
    assert "UNRELATED_MARKER" not in prompts[0]


def test_grounded_finding_in_new_file_returns_to_developer_when_tests_pass(
    tmp_path, monkeypatch
):
    finding = {
        "kind": "code",
        "file": "newmod.py",
        "requirement": REQUEST,
        "evidence": "return 41",
        "fix": "Return 42.",
    }
    app, _, _ = _setup(tmp_path, monkeypatch, _qa_json("FAILED", [finding]))

    app.step_testing()

    assert app.state["state"] == "IMPLEMENTING"
    last = app.state["tasks"][-1]
    assert last["id"].startswith("FIX-QA")
    assert "return 41" in last["description"]


def test_qa_pauses_when_untracked_evidence_cannot_be_read(tmp_path, monkeypatch):
    app, _, prompts = _setup(tmp_path, monkeypatch, _qa_json("PASSED", []))

    def boom(_status):
        raise RuntimeError("boom")

    monkeypatch.setattr(app.reviewer, "_untracked_diffs", boom)

    app.step_testing()

    assert prompts == []
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Orchestrator"
    assert app.state["resume_state"] == "TESTING"
    assert "boom" in app.state["human_review_details"]


def test_qa_includes_nested_untracked_target_with_spaces_and_non_ascii(
    tmp_path, monkeypatch
):
    target = "sub dir/café mod.py"
    request = f"Add {target} that returns bonjour."
    finding = {
        "kind": "code",
        "file": target,
        "requirement": request,
        "evidence": "return 'salut'",
        "fix": "Return 'bonjour'.",
    }
    app, worktree, prompts = _setup(
        tmp_path, monkeypatch, _qa_json("FAILED", [finding])
    )
    app.request_path.write_text(request, encoding="utf-8")
    app.requirements_path.write_text(request, encoding="utf-8")
    app.state["tasks"][0]["target_files"] = [target]
    (worktree / "newmod.py").unlink()
    nested_dir = worktree / "sub dir"
    nested_dir.mkdir()
    (nested_dir / "café mod.py").write_text(
        "def greet():\n    return 'salut'\n", encoding="utf-8"
    )
    (nested_dir / "other.py").write_text("UNRELATED_NESTED\n", encoding="utf-8")

    app.step_testing()

    assert "return 'salut'" in prompts[0]
    assert "UNRELATED_NESTED" not in prompts[0]
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["tasks"][-1]["id"].startswith("FIX-QA")


def test_qa_combines_tracked_and_untracked_targets_without_duplicating_tracked_diff(
    tmp_path, monkeypatch
):
    app, worktree = _init_git_project_with_worktree(
        tmp_path,
        monkeypatch,
        {"app.py": b"x = 1\n", "old.py": b"OLD_MARKER = 1\n"},
    )
    app.request_path.write_text(REQUEST, encoding="utf-8")
    app.requirements_path.write_text(REQUEST, encoding="utf-8")
    app.plan_path.write_text(
        "Update app.py, delete old.py, add newmod.py.", encoding="utf-8"
    )
    app.config["test_command"] = f"{shlex.quote(sys.executable)} -c pass"
    app.state.update(
        state="TESTING",
        tasks=[
            {
                "id": "T1",
                "description": "Update tracked files and add newmod.py",
                "status": "completed",
                "target_files": ["app.py", "old.py", "newmod.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    (worktree / "app.py").write_text("x = 2\n", encoding="utf-8")
    (worktree / "old.py").unlink()
    (worktree / "newmod.py").write_text(
        "def answer():\n    return 41\n", encoding="utf-8"
    )
    prompts = []

    def call_agent(role, prompt, *args, **kwargs):
        prompts.append(prompt)
        return _qa_json("PASSED", [])

    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "call_agent", call_agent)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.roles.qa.scoring.record_event", Mock())

    app.step_testing()

    prompt = prompts[0]
    assert "+x = 2" in prompt
    assert "-OLD_MARKER = 1" in prompt
    assert "+    return 41" in prompt
    assert prompt.count("diff --git a/app.py b/app.py") == 1
    assert prompt.count("diff --git a/old.py b/old.py") == 1


def test_qa_empty_target_files_scans_all_untracked_files(tmp_path, monkeypatch):
    app, _, prompts = _setup(tmp_path, monkeypatch, _qa_json("PASSED", []))
    app.state["tasks"][0]["target_files"] = []

    app.step_testing()

    assert "return 41" in prompts[0]


def test_large_untracked_file_truncated_in_prompt_still_grounds_finding(
    tmp_path, monkeypatch
):
    middle_token = "MIDDLE_DEFECT_TOKEN = 999"
    finding = {
        "kind": "code",
        "file": "newmod.py",
        "requirement": REQUEST,
        "evidence": middle_token,
        "fix": "Return 42.",
    }
    response = _qa_json("FAILED", [finding])
    app, worktree, prompts = _setup(tmp_path, monkeypatch, response)
    padding = "\n".join(f"pad_{i} = {i}" for i in range(200))
    (worktree / "newmod.py").write_text(
        f"{padding}\n{middle_token}\n{padding}\n", encoding="utf-8"
    )
    validated = []

    def validating_call_agent(role, prompt, system, images, validator, schema):
        prompts.append(prompt)
        validated.append(validator(response))
        return response

    monkeypatch.setattr(app, "call_agent", validating_call_agent)

    app.step_testing()

    assert validated == [True]
    assert "TRUNCATED" in prompts[0]
    assert middle_token not in prompts[0]
    assert app.state["state"] == "IMPLEMENTING"
    last = app.state["tasks"][-1]
    assert last["id"].startswith("FIX-QA")
    assert middle_token in last["description"]


def test_qa_pauses_on_git_status_failure_and_resumes_via_continue(
    tmp_path, monkeypatch
):
    app, _, prompts = _setup(tmp_path, monkeypatch, _qa_json("PASSED", []))
    real_run_command = app.run_command

    def failing_status(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "status"]:
            return 128, "fatal: bad index"
        return real_run_command(cmd, *args, **kwargs)

    monkeypatch.setattr(app, "run_command", failing_status)

    app.step_testing()

    assert prompts == []
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Orchestrator"
    assert app.state["resume_state"] == "TESTING"
    assert "fatal: bad index" in app.state["human_review_details"]

    assert apply_continue(app) is True
    assert app.state["state"] == "TESTING"


def _owner_commit_on_master(tmp_path):
    (tmp_path / "owner_feature.py").write_text(
        "OWNER_FEATURE = True\n", encoding="utf-8"
    )
    _git(tmp_path, "add", "owner_feature.py")
    _git(tmp_path, "commit", "-q", "-m", "owner work")


def test_qa_evidence_excludes_target_branch_commits_made_after_the_task_branched(
    tmp_path, monkeypatch
):
    app, _, prompts = _setup(tmp_path, monkeypatch, _qa_json("PASSED", []))
    _owner_commit_on_master(tmp_path)

    app.step_testing()

    assert "OWNER_FEATURE" not in prompts[0]
    assert "return 41" in prompts[0]
    assert app.state["state"] == "REVIEWING_CODE"


def test_qa_evidence_keeps_tracked_task_edits_relative_to_shared_baseline(
    tmp_path, monkeypatch
):
    app, worktree, prompts = _setup(tmp_path, monkeypatch, _qa_json("PASSED", []))
    _owner_commit_on_master(tmp_path)
    (worktree / "app.py").write_text("x = 2\n", encoding="utf-8")

    app.step_testing()

    assert "+x = 2" in prompts[0]
    assert "OWNER_FEATURE" not in prompts[0]


def test_qa_pauses_when_task_diff_fails(tmp_path, monkeypatch):
    app, _, prompts = _setup(tmp_path, monkeypatch, _qa_json("PASSED", []))
    real_run_command = app.run_command

    def failing_diff(cmd, *args, **kwargs):
        # Only the task diff fails; reading the untracked target (--no-index) still
        # works, so the pause can only come from the task-diff check.
        if cmd[:2] == ["git", "diff"] and "--no-index" not in cmd:
            return 128, "fatal: bad revision"
        return real_run_command(cmd, *args, **kwargs)

    monkeypatch.setattr(app, "run_command", failing_diff)

    app.step_testing()

    assert prompts == []
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Orchestrator"
    assert app.state["resume_state"] == "TESTING"
    assert "fatal: bad revision" in app.state["human_review_details"]


def _configure_qa_mocks(app, monkeypatch, response):
    prompts = []

    def call_agent(role, prompt, *args, **kwargs):
        prompts.append(prompt)
        return response

    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "senior")], {"T1": "qa-1"})),
    )
    monkeypatch.setattr(app, "call_agent", call_agent)
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())
    monkeypatch.setattr(app, "get_active_model_for_role", Mock(return_value="offline"))
    monkeypatch.setattr("orchestrator.roles.qa.scoring.record_event", Mock())
    return prompts


def test_qa_evidence_shows_committed_task_changes_when_target_branch_diverges(
    tmp_path, monkeypatch
):
    app, worktree = _init_git_project_with_worktree(
        tmp_path,
        monkeypatch,
        {
            "app.py": b"x = 1\n",
            "shared.py": b"SHARED = 'base'\n",
            "legacy.py": b"LEGACY = 1\n",
        },
    )
    app.request_path.write_text("Update app.py only.", encoding="utf-8")
    app.requirements_path.write_text("Update app.py only.", encoding="utf-8")
    app.plan_path.write_text("Update app.py.", encoding="utf-8")
    app.config["test_command"] = f"{shlex.quote(sys.executable)} -c pass"
    app.state.update(
        state="TESTING",
        tasks=[
            {
                "id": "T1",
                "description": "Update app.py",
                "status": "completed",
                "target_files": ["app.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    prompts = _configure_qa_mocks(app, monkeypatch, _qa_json("PASSED", []))

    (tmp_path / "shared.py").write_text("SHARED = 'owner'\n", encoding="utf-8")
    (tmp_path / "legacy.py").unlink()
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "owner diverges")

    (worktree / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(worktree, "add", "app.py")
    _git(worktree, "commit", "-q", "-m", "committed task edit")

    app.step_testing()

    assert "-x = 1" in prompts[0]
    assert "+x = 2" in prompts[0]
    assert "SHARED" not in prompts[0]
    assert "LEGACY" not in prompts[0]
    assert app.state["state"] == "REVIEWING_CODE"


def test_qa_evidence_in_non_worktree_mode_shows_uncommitted_changes(
    tmp_path, monkeypatch
):
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "config", "user.email", "offline@example.com")
    _git(tmp_path, "config", "user.name", "Offline Test")
    (tmp_path / ".gitignore").write_text(
        ".ai-company*\nbrain.db*\n__pycache__/\n", encoding="utf-8"
    )
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "baseline")
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network call")),
    )

    app = AgentOrchestrator(tmp_path)
    app.init_project()
    app.config["use_worktree"] = False
    app.config["test_command"] = f"{shlex.quote(sys.executable)} -c pass"
    app.request_path.write_text(REQUEST, encoding="utf-8")
    app.requirements_path.write_text(REQUEST, encoding="utf-8")
    app.plan_path.write_text("Update app.py and add newmod.py.", encoding="utf-8")
    app.state.update(
        state="TESTING",
        tasks=[
            {
                "id": "T1",
                "description": "Update app.py and add newmod.py",
                "status": "completed",
                "target_files": ["app.py", "newmod.py"],
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
    )
    (tmp_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "newmod.py").write_text(
        "def answer():\n    return 41\n", encoding="utf-8"
    )
    prompts = _configure_qa_mocks(app, monkeypatch, _qa_json("PASSED", []))

    app.step_testing()

    assert "+x = 2" in prompts[0]
    assert "return 41" in prompts[0]
    assert app.state["state"] == "REVIEWING_CODE"


@pytest.mark.parametrize(
    ("merge_base_result", "expected_detail"),
    [
        (
            (128, "fatal: Not a valid object name master"),
            "fatal: Not a valid object name master",
        ),
        ((0, "   \n"), "Git returned an empty shared baseline"),
    ],
)
def test_qa_pauses_on_merge_base_failure_and_resumes_via_continue(
    tmp_path, monkeypatch, merge_base_result, expected_detail
):
    app, _, prompts = _setup(tmp_path, monkeypatch, _qa_json("PASSED", []))
    real_run_command = app.run_command

    def failing_merge_base(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "merge-base"]:
            return merge_base_result
        return real_run_command(cmd, *args, **kwargs)

    monkeypatch.setattr(app, "run_command", failing_merge_base)

    app.step_testing()

    assert prompts == []
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "Orchestrator"
    assert app.state["resume_state"] == "TESTING"
    assert "Git QA evidence failed:" in app.state["human_review_details"]
    assert expected_detail in app.state["human_review_details"]

    monkeypatch.setattr(app, "run_command", real_run_command)
    assert apply_continue(app) is True
    assert app.state["state"] == "TESTING"

    app.step_testing()

    assert app.state["state"] == "REVIEWING_CODE"


def test_qa_cannot_ground_finding_on_later_target_branch_commit(tmp_path, monkeypatch):
    finding = {
        "kind": "code",
        "file": "app.py",
        "requirement": "Only modify app.py.",
        "evidence": "OWNER_LINE = 99",
        "fix": "Remove OWNER_LINE.",
    }
    response = _qa_json("FAILED", [finding])
    app, worktree, prompts = _setup(tmp_path, monkeypatch, response)
    monkeypatch.delattr(app, "call_agent")
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["qa_senior"] = [["codex", "auto"]]
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))

    def fake_codex(*args, **kwargs):
        prompts.append(kwargs["prompt"])
        return response

    monkeypatch.setitem(model_calls.ADAPTERS, "codex", fake_codex)
    app.request_path.write_text("Only modify app.py.", encoding="utf-8")
    app.requirements_path.write_text("Only modify app.py.", encoding="utf-8")
    app.state["tasks"][0]["target_files"] = ["app.py"]
    (worktree / "newmod.py").unlink()
    (worktree / "app.py").write_text("x = 2\n", encoding="utf-8")

    (tmp_path / "app.py").write_text("x = 1\nOWNER_LINE = 99\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-q", "-m", "owner modifies app.py")

    app.step_testing()

    assert "OWNER_LINE" not in prompts[0]
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "QA_RESPONSE"
    assert len(app.state["tasks"]) == 1
