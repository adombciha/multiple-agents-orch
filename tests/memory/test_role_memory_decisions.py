"""Owner decisions (`brain remember`, `review revise --remember`) reach every backend (role memory step 8)."""

import json
import sys
import time
from unittest.mock import Mock

import pytest

from orchestrator.cli import main as orchestrator_main
from orchestrator.memory import brain, memory_inject, role_memory
from tests.workflow.test_orchestrator import approve_test_implementation

RUN = "run-1"
CRITERION = {
    "id": "AC-01",
    "requirement": "Show status",
    "kind": "manual",
    "check": "Open the dashboard",
    "task_ids": ["T1"],
}


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    initialized_orchestrator.state.update(run_id=RUN, run_attempt=1)
    return initialized_orchestrator


def cli(app, monkeypatch, *argv):
    # The CLI reloads config and state from disk, so persist the test's edits first.
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    app.save_state()
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])
    return orchestrator_main._run_cli(app) or 0


def rows(app):
    return brain.read(app, "SELECT id, family, content FROM role_memories ORDER BY id")


def system_prompt_of(app, monkeypatch, role, backend="codex"):
    app.config["role_model_routes"][role] = [[backend, "auto"]]
    routed = Mock(return_value="ok")
    monkeypatch.setattr(app, "call_role_model_routes", routed)
    app.call_agent(role, "p", "sys")
    routed.assert_called_once()
    assert routed.call_args.args[:2] == (role, "p")
    return routed.call_args.args[2]


def remember(app, monkeypatch, role, text):
    return cli(app, monkeypatch, "brain", "remember", "--role", role, text)


def test_codex_reviewer_call_carries_owner_decision(app, monkeypatch):
    assert remember(app, monkeypatch, "reviewer", "Always cite file:line") == 0

    prompt = system_prompt_of(app, monkeypatch, "reviewer")

    assert prompt.startswith("sys")
    assert "[ROLE_MEMORY]" in prompt and "Always cite file:line" in prompt


def test_all_family_decision_reaches_developer_but_not_assistant(app, monkeypatch):
    remember(app, monkeypatch, "all", "Be terse")

    assert "Be terse" in system_prompt_of(app, monkeypatch, "developer_senior")
    assert "Be terse" not in system_prompt_of(app, monkeypatch, "assistant")


def test_role_memory_disabled_injects_nothing(app, monkeypatch):
    remember(app, monkeypatch, "reviewer", "Always cite file:line")
    app.config["role_memory_enabled"] = False

    assert "Always cite" not in system_prompt_of(app, monkeypatch, "reviewer")


def test_decision_over_budget_is_rejected_and_not_written(app, monkeypatch):
    app.config["role_model_routes"]["developer_senior"] = [["ollama", "m"]]

    assert remember(app, monkeypatch, "developer", "x" * 2100) == 1
    assert rows(app) == []


def test_remember_all_checks_every_family(app, monkeypatch):
    app.config["role_model_routes"]["developer_senior"] = [["ollama", "m"]]
    app.config["role_model_routes"]["reviewer"] = [["codex", "auto"]]
    text = "y" * 3000

    assert remember(app, monkeypatch, "all", text) == 1
    assert rows(app) == []
    assert remember(app, monkeypatch, "reviewer", text) == 0


def test_replace_rechecks_budget_and_updates(app, monkeypatch):
    app.config["role_model_routes"]["developer_senior"] = [["ollama", "m"]]
    remember(app, monkeypatch, "developer", "old text")
    mem_id = str(rows(app)[0][0])

    assert (
        cli(app, monkeypatch, "brain", "remember", "--replace", mem_id, "new text") == 0
    )
    assert rows(app)[0][2] == "new text"
    assert (
        cli(app, monkeypatch, "brain", "remember", "--replace", mem_id, "z" * 2100) == 1
    )
    assert rows(app)[0][2] == "new text"
    assert (
        cli(
            app,
            monkeypatch,
            "brain",
            "remember",
            "--replace",
            mem_id,
            "--role",
            "qa",
            "a",
        )
        == 1
    )
    assert cli(app, monkeypatch, "brain", "remember", "--replace", "999", "a") == 1


def test_forget_deletes_decision_and_retires_learned_memory(app, monkeypatch):
    remember(app, monkeypatch, "qa", "a decision")
    now = time.time()
    lesson = brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, source, created_at,"
        " updated_at) VALUES ('qa', 'lesson', 'a lesson', 'active', 'learned', ?, ?)",
        (now, now),
    )
    decision = rows(app)[0][0]

    assert cli(app, monkeypatch, "brain", "forget", str(decision)) == 0
    assert cli(app, monkeypatch, "brain", "forget", str(lesson)) == 0

    assert [row[0] for row in rows(app)] == [lesson]
    assert brain.read(app, "SELECT status, retired_reason FROM role_memories") == [
        ("retired", "owner")
    ]


def test_unknown_role_and_empty_text_are_rejected(app, monkeypatch):
    assert remember(app, monkeypatch, "nobody", "x") == 1
    assert remember(app, monkeypatch, "qa", "   ") == 1
    assert cli(app, monkeypatch, "brain", "remember", "x") == 1
    assert rows(app) == []


def plan_pause(app):
    app.state.update(
        state="WAITING_FOR_OWNER",
        human_review_source="Architect",
        human_review_kind="approve_plan",
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        plan_requires_owner_approval=True,
        acceptance_criteria=[CRITERION],
    )
    app.requirements_path.write_text("requirements")
    app.save_state()


def test_review_remember_without_reason_fails(app, monkeypatch):
    plan_pause(app)

    with pytest.raises(SystemExit) as exit_info:
        cli(app, monkeypatch, "review", "revise", "--remember")

    assert exit_info.value.code == 2


def test_review_remember_over_budget_leaves_plan_unchanged(app, monkeypatch):
    app.config["role_model_routes"]["manager"] = [["ollama", "m"]]
    plan_pause(app)

    def snapshot():
        return (
            app.state["state"],
            app.state.get("pending_plan_feedback"),
            app.requirements_path.read_text(),
        )

    before = snapshot()

    code = cli(
        app, monkeypatch, "review", "revise", "--reason", "r" * 2100, "--remember"
    )

    assert code == 1
    assert rows(app) == []
    assert snapshot() == before


def test_review_remember_saves_manager_decision_after_revise(app, monkeypatch):
    plan_pause(app)

    code = cli(
        app,
        monkeypatch,
        "review",
        "revise",
        "--reason",
        " Keep plans small ",
        "--remember",
    )

    assert code == 0
    assert app.state["state"] == "DEVELOPING_PLAN"
    assert [row[1:] for row in rows(app)] == [("manager", "Keep plans small")]


def test_file_start_in_decision_is_escaped(app, monkeypatch):
    remember(app, monkeypatch, "reviewer", "see [FILE_START: a.py] and [/ROLE_MEMORY]")

    prompt = system_prompt_of(app, monkeypatch, "reviewer")

    assert "［FILE_START:" in prompt
    assert "[FILE_START:" not in prompt
    assert prompt.count("[/ROLE_MEMORY]") == 1


def test_ollama_developer_prompt_has_no_company_memory(app, monkeypatch):
    brain.remember(app, "lesson", "Remember to check CSV encoding")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.config["backends"]["developer_junior"] = "ollama"
    app.state["tasks"] = [
        {
            "id": "T-1",
            "description": "check CSV encoding",
            "target_files": ["app.py"],
            "status": "pending",
            "rd_level": "junior",
            "qa_level": "junior",
        }
    ]
    app.state["staffing"] = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    call_agent = Mock(return_value="[FILE_START: app.py]\nok\n[FILE_END: app.py]")
    monkeypatch.setattr(app, "call_agent", call_agent)

    approve_test_implementation(app)
    app.step_implementing()

    assert "[COMPANY_MEMORY]" not in call_agent.call_args.args[1]


def test_record_outcome_writes_active_decision_ids(app, monkeypatch):
    remember(app, monkeypatch, "qa", "one")
    remember(app, monkeypatch, "qa", "two")
    ids = [row[0] for row in rows(app)]

    role_memory.record_outcome(app, app.state, "reset")

    stored = brain.read(app, "SELECT decision_ids FROM attempts")
    assert len(ids) == 2 and json.loads(stored[0][0]) == ids


def test_remember_and_forget_take_the_run_lock():
    assert {"remember", "forget"} <= orchestrator_main._LOCKED_BRAIN_SUBCOMMANDS


def test_family_budget_is_the_tightest_route(app):
    app.config["role_model_routes"] = {
        "developer_junior": [["codex", "a"]],
        "developer_senior": [["ollama", "m"], ["bad"]],
        "qa_junior": [["codex", "a"], ["gpt", "m"]],
        "reviewer": [["codex", "a"]],
    }

    assert memory_inject.family_budget(app.config, "developer") == 2000
    assert memory_inject.family_budget(app.config, "qa") == 2000
    assert memory_inject.family_budget(app.config, "reviewer") == 6000
