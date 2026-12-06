"""Revision fix tasks must not reuse an earlier task's id (and its per-task state)."""

import json
from unittest.mock import Mock

import pytest

from orchestrator import main as orchestrator_main
from orchestrator.core import backends, delivery

REJECTED = '{"status":"REJECTED","feedback":["fix it"],"process_feedback":[]}'


def _done(task_id):
    return {
        "id": task_id,
        "description": "d",
        "target_files": ["app.py"],
        "status": "completed",
        "rd_level": "junior",
        "qa_level": "junior",
    }


def _prepare_stage_files(app):
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.test_results_path.write_text("tests", encoding="utf-8")


def test_reviewer_fix_after_reset_revisions_gets_fresh_id(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    old_ids = ["T-1", "FIX-REV-1", "FIX-REV-2", "HUMAN-REVIEW-1"]
    app.state["tasks"] = [_done(i) for i in old_ids]
    app.state["code_revisions"] = 1
    app.state["task_developer_calls"] = {"FIX-REV-2": 6}
    monkeypatch.setattr(app, "call_agent", Mock(return_value=REJECTED))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    app.step_reviewing_code()

    ids = [t["id"] for t in app.state["tasks"]]
    new_id = ids[-1]
    assert new_id not in old_ids
    assert new_id == "FIX-REV-3"
    assert len(ids) == len(set(ids))
    assert app.state["task_developer_calls"].get(new_id, 0) == 0


def test_qa_fix_after_replan_ignores_stale_per_task_state(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state["tasks"] = [_done("T-1")]
    app.state["staffing"] = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    app.state["code_revisions"] = 0
    app.state["task_developer_calls"] = {"FIX-QA-1": 6}
    app.state["task_contract_failures"] = {"FIX-QA-1": {"agy/m": {"count": 1}}}
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "tests failed")))
    monkeypatch.setattr(
        app, "call_agent", Mock(return_value="QA_STATUS: FAILED\napp.py fails.")
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    app.step_testing()

    new_id = app.state["tasks"][-1]["id"]
    assert new_id == "FIX-QA-2"
    assert new_id not in app.state["task_developer_calls"]
    assert new_id not in app.state["task_contract_failures"]


def test_human_review_revise_skips_used_id(initialized_orchestrator):
    app = initialized_orchestrator
    app.state.update(
        {
            "state": "WAITING_FOR_OWNER",
            "human_review_source": "Reviewer",
            "human_review_details": "Fix it.",
            "pass_state": "COMPLETED",
            "resume_state": "IMPLEMENTING",
            "code_revisions": 2,
            "tasks": [_done("HUMAN-REVIEW-1")],
        }
    )

    orchestrator_main.apply_review_decision(app, "revise", True)

    ids = [t["id"] for t in app.state["tasks"]]
    assert ids[-1] == "HUMAN-REVIEW-2"
    assert app.state["code_revisions"] == 1
    assert len(ids) == len(set(ids))


def test_revision_task_id_treats_split_children_as_used(initialized_orchestrator):
    app = initialized_orchestrator
    app.state["code_revisions"] = 1

    app.state["tasks"] = [_done("FIX-QA-1-1")]
    assert app.revision_task_id("FIX-QA") == "FIX-QA-2"

    app.state["tasks"] = [_done("FIX-QA-10")]
    assert app.revision_task_id("FIX-QA") == "FIX-QA-1"

    app.state["tasks"] = [_done("HUMAN-REVIEW-AC-123")]
    assert app.revision_task_id("HUMAN-REVIEW") == "HUMAN-REVIEW-1"

    app.state["tasks"] = []
    app.state["task_developer_calls"] = None
    app.state.pop("task_error_signatures", None)
    assert app.revision_task_id("FIX-REV") == "FIX-REV-1"
    app.state.clear()
    assert app.revision_task_id("FIX-REV") == "FIX-REV-0"


def test_continue_then_reviewer_rejection_does_not_hit_inherited_call_limit(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    app.state["tasks"] = [_done("T-1")]
    app.config["max_plan_escalations"] = 0
    monkeypatch.setattr(app, "call_agent", Mock(return_value=REJECTED))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    for _ in range(2):  # two automatic revisions, each burning the call budget
        app.step_reviewing_code()
        app.state["task_developer_calls"] = {app.state["tasks"][-1]["id"]: 6}
        app.state["tasks"][-1]["status"] = "completed"
    app.step_reviewing_code()  # third rejection: no budget left, owner pause
    assert app.state["state"] == "WAITING_FOR_OWNER"

    orchestrator_main.apply_continue(app)
    app.state["tasks"][-1]["status"] = "completed"
    app.state["state"] = "REVIEWING_CODE"
    app.step_reviewing_code()

    ids = [t["id"] for t in app.state["tasks"]]
    assert len(ids) == len(set(ids))
    assert app.state["task_developer_calls"].get(ids[-1], 0) == 0


@pytest.mark.parametrize(
    ("state_key", "entry_value"),
    [
        ("task_developer_calls", 6),
        ("task_contract_failures", {"agy/m": {"count": 1}}),
        ("task_error_signatures", ["sig-1"]),
        ("task_failed_model_routes", ["agy/m"]),
        ("task_developer_promotions", {"developer_junior": "developer_middle"}),
        ("task_backend_overrides", "claude"),
    ],
)
def test_revision_task_id_respects_all_per_task_state_dicts_and_split_children(
    initialized_orchestrator, state_key, entry_value
):
    app = initialized_orchestrator
    app.state["tasks"] = []
    app.state["code_revisions"] = 1

    # Exact id in per-task state blocks reuse even when tasks list was replaced.
    app.state[state_key] = {"FIX-REV-1": entry_value}
    assert app.revision_task_id("FIX-REV") == "FIX-REV-2"

    # Split-child id in per-task state also blocks the parent revision number.
    app.state[state_key] = {"FIX-REV-1-1": entry_value}
    assert app.revision_task_id("FIX-REV") == "FIX-REV-2"

    # Unrelated prefixes and higher numbers with same digit prefix do not block.
    app.state[state_key] = {"FIX-QA-1": entry_value, "FIX-REV-10": entry_value}
    assert app.revision_task_id("FIX-REV") == "FIX-REV-1"


def test_revision_task_id_starts_at_code_revisions_and_skips_across_sources(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state["code_revisions"] = 2
    app.state["tasks"] = [_done("FIX-QA-2")]
    app.state["task_backend_overrides"] = {"FIX-QA-3": "claude"}

    # Must not backfill FIX-QA-1; must skip contiguous ids across tasks and dicts.
    assert app.revision_task_id("FIX-QA") == "FIX-QA-4"


def test_qa_replan_escalation_then_failure_skips_all_prior_fix_ids(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.state["tasks"] = [_done("T-1")]
    app.state["staffing"] = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    app.config["max_revisions"] = 2
    app.config["max_plan_escalations"] = 1
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "tests failed")))
    monkeypatch.setattr(
        app, "call_agent", Mock(return_value="QA_STATUS: FAILED\napp.py fails.")
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    for _ in range(2):
        app.step_testing()
        fix_id = app.state["tasks"][-1]["id"]
        app.state.setdefault("task_developer_calls", {})[fix_id] = 6
        app.state.setdefault("task_error_signatures", {})[fix_id] = ["err"]
        app.state["tasks"][-1]["status"] = "completed"

    # Third failure exhausts max_revisions and escalates to replan, resetting code_revisions.
    app.step_testing()
    assert app.state["state"] == "DEVELOPING_PLAN"
    assert app.state["code_revisions"] == 0

    # Simulate Manager replan replacing tasks while per-task dicts remain intact.
    app.state["tasks"] = [_done("T-1")]
    app.state["state"] = "TESTING"
    app.step_testing()

    new_id = app.state["tasks"][-1]["id"]
    assert new_id == "FIX-QA-3"
    assert app.state["task_developer_calls"].get(new_id, 0) == 0
    assert new_id not in app.state["task_error_signatures"]


def test_human_review_revise_without_reset_skips_stale_per_task_id(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state.update(
        {
            "state": "WAITING_FOR_OWNER",
            "human_review_source": "QA",
            "human_review_details": "Fix regression.",
            "pass_state": "REVIEWING_CODE",
            "resume_state": "IMPLEMENTING",
            "code_revisions": 1,
            "tasks": [_done("T-1")],
            "task_developer_calls": {"HUMAN-REVIEW-2": 6},
            "task_error_signatures": {"HUMAN-REVIEW-2": ["sig"]},
        }
    )

    orchestrator_main.apply_review_decision(app, "revise", False)

    new_id = app.state["tasks"][-1]["id"]
    assert app.state["code_revisions"] == 2
    assert new_id == "HUMAN-REVIEW-3"
    assert app.state["task_developer_calls"].get(new_id, 0) == 0
    assert new_id not in app.state["task_error_signatures"]


def test_repeated_continue_cycles_produce_unique_human_review_and_fix_ids(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _prepare_stage_files(app)
    app.state["tasks"] = [_done("T-1")]
    app.config["max_revisions"] = 2
    app.config["max_plan_escalations"] = 0
    monkeypatch.setattr(app, "call_agent", Mock(return_value=REJECTED))
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    def burn_and_complete_last():
        last = app.state["tasks"][-1]
        app.state.setdefault("task_developer_calls", {})[last["id"]] = 6
        last["status"] = "completed"

    # Initial two auto-revisions (FIX-REV-1, FIX-REV-2), then pause.
    for _ in range(2):
        app.step_reviewing_code()
        burn_and_complete_last()
    app.step_reviewing_code()
    assert app.state["state"] == "WAITING_FOR_OWNER"

    # First continue -> HUMAN-REVIEW-1, then reject -> FIX-REV-3, then pause.
    orchestrator_main.apply_continue(app)
    assert app.state["tasks"][-1]["id"] == "HUMAN-REVIEW-1"
    burn_and_complete_last()
    app.state["state"] = "REVIEWING_CODE"
    app.step_reviewing_code()
    assert app.state["tasks"][-1]["id"] == "FIX-REV-3"
    burn_and_complete_last()
    app.state["state"] = "REVIEWING_CODE"
    app.step_reviewing_code()
    assert app.state["state"] == "WAITING_FOR_OWNER"

    # Second continue -> HUMAN-REVIEW-2, then reject -> FIX-REV-4.
    orchestrator_main.apply_continue(app)
    assert app.state["tasks"][-1]["id"] == "HUMAN-REVIEW-2"
    assert app.state["task_developer_calls"].get("HUMAN-REVIEW-2", 0) == 0
    burn_and_complete_last()
    app.state["state"] = "REVIEWING_CODE"
    app.step_reviewing_code()

    ids = [t["id"] for t in app.state["tasks"]]
    assert ids[-1] == "FIX-REV-4"
    assert len(ids) == len(set(ids))
    assert app.state["task_developer_calls"].get("FIX-REV-4", 0) == 0


def test_worktree_repair_task_skips_split_children_and_per_task_records(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state["tasks"] = [_done("T-1"), _done("FIX-MERGE-1-1"), _done("FIX-MERGE-1-2")]
    app.state["task_developer_calls"] = {"FIX-MERGE-1-1": 6, "FIX-MERGE-1-2": 6}
    app.state["worktree_conflict_files"] = ["a.py", "b.py"]
    app.state["worktree_merge_error"] = "conflict"

    task = app.queue_worktree_repair_task()

    ids = [t["id"] for t in app.state["tasks"]]
    assert task["id"] == "FIX-MERGE-2"
    assert len(ids) == len(set(ids))
    assert app.state["state"] == "IMPLEMENTING"


def test_worktree_repair_task_skips_ids_only_left_in_per_task_state(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state["tasks"] = [_done("T-1")]
    app.state["task_developer_calls"] = {"FIX-MERGE-1": 3}
    app.state["worktree_conflict_files"] = ["a.py"]

    assert app.queue_worktree_repair_task()["id"] == "FIX-MERGE-2"


def test_first_worktree_repair_task_ignores_code_revisions(initialized_orchestrator):
    app = initialized_orchestrator
    app.state["tasks"] = [_done("T-1")]
    app.state["code_revisions"] = 3
    app.state["worktree_conflict_files"] = ["a.py"]

    assert app.queue_worktree_repair_task()["id"] == "FIX-MERGE-1"


def test_queue_worktree_repair_task_skips_plain_fix_merge_and_persists_action_items(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state["tasks"] = [_done("T-1"), _done("FIX-MERGE-1")]
    app.state["worktree_conflict_files"] = ["a.py"]
    app.state["worktree_merge_error"] = "conflict details"

    second = app.queue_worktree_repair_task()

    assert second["id"] == "FIX-MERGE-2"
    assert second["target_files"] == ["a.py"]
    assert "conflict details" in second["description"]
    assert "worktree_conflict_files" not in app.state
    assert "worktree_merge_error" not in app.state
    saved_items = json.loads(app.action_items_path.read_text(encoding="utf-8"))
    assert [t["id"] for t in saved_items] == ["T-1", "FIX-MERGE-1", "FIX-MERGE-2"]

    # A subsequent failure with no optional conflict metadata still gets the next id.
    third = app.queue_worktree_repair_task()
    assert third["id"] == "FIX-MERGE-3"
    assert third["target_files"] == []
    assert "Unknown Git merge failure." in third["description"]


@pytest.mark.parametrize(
    ("state_key", "entry_value"),
    [
        ("task_developer_calls", 6),
        ("task_contract_failures", {"agy/m": {"count": 1}}),
        ("task_error_signatures", ["sig-1"]),
        ("task_failed_model_routes", ["agy/m"]),
        ("task_developer_promotions", {"developer_junior": "developer_middle"}),
        ("task_backend_overrides", "codex"),
    ],
)
def test_queue_worktree_repair_task_respects_split_child_in_all_per_task_dicts(
    initialized_orchestrator, state_key, entry_value
):
    app = initialized_orchestrator
    app.state["tasks"] = [_done("T-1")]
    app.state[state_key] = {"FIX-MERGE-1-2": entry_value}
    app.state["worktree_conflict_files"] = ["a.py"]

    assert app.queue_worktree_repair_task()["id"] == "FIX-MERGE-2"


def test_queue_worktree_repair_task_ignores_higher_prefix_digits_and_other_prefixes(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state["tasks"] = [
        _done("T-1"),
        _done("FIX-MERGE-10"),
        _done("FIX-MERGE-10-1"),
        _done("FIX-DELIVERY-1"),
        _done("FIX-REV-1"),
        _done("FIX-QA-1"),
    ]
    app.state["task_developer_calls"] = {
        "FIX-MERGE-10": 6,
        "FIX-MERGE-10-1": 6,
        "FIX-DELIVERY-1": 6,
    }
    app.state["worktree_conflict_files"] = ["a.py"]

    assert app.queue_worktree_repair_task()["id"] == "FIX-MERGE-1"


def test_revision_task_id_explicit_zero_start_overrides_code_revisions(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.state["code_revisions"] = 4
    app.state["tasks"] = [_done("T-1")]

    assert app.revision_task_id("FIX-MERGE", 0) == "FIX-MERGE-0"

    app.state["tasks"].append(_done("FIX-MERGE-0-1"))
    assert app.revision_task_id("FIX-MERGE", 0) == "FIX-MERGE-1"


def test_second_merge_failure_via_manager_splits_with_fresh_call_budget(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.requirements_path.write_text("Fix merge conflicts.", encoding="utf-8")
    app.plan_path.write_text("Plan.", encoding="utf-8")
    (app.workspace / "a.py").write_text("a = 1\n", encoding="utf-8")
    (app.workspace / "b.py").write_text("b = 1\n", encoding="utf-8")
    app.config["use_worktree"] = False
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["developer_senior"] = [["codex", "auto"]]
    app.state.update(
        {
            "state": "WAITING_FOR_DELIVERY",
            "staffing": {"rd": {"senior": 1, "junior": 1}, "qa": {"senior": 1}},
            "tasks": [_done("T-1"), _done("FIX-MERGE-1-1"), _done("FIX-MERGE-1-2")],
            "task_developer_calls": {"FIX-MERGE-1-1": 6, "FIX-MERGE-1-2": 6},
            "worktree_conflict_files": ["a.py", "b.py"],
            "worktree_merge_error": "merge conflict",
            "worktree_failure_stage": "merge",
            "delivery_artifacts_prepared": True,
            "changelog_written": True,
            "delivery_preview": {"scheduled_operation": "merge"},
            "delivery_preview_presented": True,
            "delivery_confirmed": True,
        }
    )
    monkeypatch.setattr(app.manager, "call_manager", Mock(return_value="summary"))
    monkeypatch.setattr(
        app.assistant, "generate_meeting_memory", Mock(return_value="memory")
    )
    monkeypatch.setattr(app.assistant, "generate_changelog", Mock(return_value=""))
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=False))
    monkeypatch.setattr(app, "validate_delivery_preview", Mock(return_value=True))
    monkeypatch.setattr(
        app.manager,
        "_inspect_delivery_state",
        Mock(return_value=("2 files changed", "diff", "")),
    )

    app.step_waiting_for_delivery()

    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["tasks"][-1]["id"] == "FIX-MERGE-2"

    monkeypatch.setattr(app, "prepare_implementation", Mock())
    monkeypatch.setattr(backends, "backend_available", lambda _orch, b: b == "codex")

    def fake_codex(prompt, system_prompt, role="", model=""):
        target = (
            "a.py" if "Target Files: a.py" in prompt or "`a.py`" in prompt else "b.py"
        )
        if "b.py" in prompt and "a.py" not in prompt:
            target = "b.py"
        elif "a.py" in prompt and "b.py" not in prompt:
            target = "a.py"
        return f"[FILE_START: {target}]\nupdated = True\n[FILE_END: {target}]"

    codex_mock = Mock(side_effect=fake_codex)
    monkeypatch.setattr(app, "call_codex", codex_mock)

    app.step_implementing()

    ids = [t["id"] for t in app.state["tasks"]]
    assert ids == [
        "T-1",
        "FIX-MERGE-1-1",
        "FIX-MERGE-1-2",
        "FIX-MERGE-2-1",
        "FIX-MERGE-2-2",
    ]
    assert codex_mock.call_count == 2
    assert app.state["state"] == "TESTING"
    assert app.state["task_developer_calls"]["FIX-MERGE-1-1"] == 6
    assert app.state["task_developer_calls"]["FIX-MERGE-1-2"] == 6
    assert app.state["task_developer_calls"]["FIX-MERGE-2-1"] == 1
    assert app.state["task_developer_calls"]["FIX-MERGE-2-2"] == 1


def test_delivery_deliver_repeated_merge_failures_queue_unique_fix_merge_ids(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.has_git = True
    app.config["use_worktree"] = True
    app.state.update(
        {
            "state": "COMPLETED",
            "tasks": [_done("T-1"), _done("FIX-MERGE-1-1"), _done("FIX-MERGE-1-2")],
            "task_developer_calls": {"FIX-MERGE-1-1": 6, "FIX-MERGE-1-2": 6},
            "delivery": {"delivered": False, "token": "abcdef123456"},
            "worktree_conflict_files": ["a.py"],
            "worktree_merge_error": "second merge conflict",
        }
    )
    monkeypatch.setattr(
        delivery,
        "delivery_preview",
        Mock(
            return_value={
                "target": "master",
                "feature_head": "abc123",
                "workspace_changes": [],
                "files": ["a.py"],
                "diff_stat": "1 file changed",
                "changelog_entry": "",
                "operation": "merge",
                "token": "abcdef123456",
            }
        ),
    )
    monkeypatch.setattr(app, "cleanup_worktree", Mock(return_value=False))

    assert delivery.deliver(app, "abcdef123456") is False

    ids = [t["id"] for t in app.state["tasks"]]
    assert ids[-1] == "FIX-MERGE-2"
    assert len(ids) == len(set(ids))
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["delivery"]["token"] is None
    assert app.state["delivery"]["preview"] == ""
    assert app.merge_failure_path.read_text(encoding="utf-8") == "second merge conflict"


def test_fix_delivery_numbering_stays_independent_of_fix_merge_and_code_revisions(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    (app.workspace / "app.py").write_text("x = 1  \n", encoding="utf-8")
    app.state["code_revisions"] = 4
    app.state["tasks"] = [_done("T-1"), _done("FIX-MERGE-1"), _done("FIX-MERGE-2")]
    error = RuntimeError(
        "Git delivery check failed for diff --check master:\napp.py:1: trailing whitespace."
    )

    assert app.queue_delivery_content_repair(error) is True
    assert app.state["tasks"][-1]["id"] == "FIX-DELIVERY-1"
