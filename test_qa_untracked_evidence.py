import json
import shlex
import sys
from unittest.mock import Mock

from test_run_command_encoding import _init_git_project_with_worktree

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
    monkeypatch.setattr("orchestrator.roles.qa.brain.remember", Mock())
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
