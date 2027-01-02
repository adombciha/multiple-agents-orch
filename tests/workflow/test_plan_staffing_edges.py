import pytest

from tests.workflow.test_plan_staffing_validation import _BASE_TASK, _setup_plan


def _plan(orchestrator, monkeypatch, staffing):
    _setup_plan(
        orchestrator,
        monkeypatch,
        {"tasks": [dict(_BASE_TASK)], "staffing": staffing},
    )
    orchestrator.step_developing_plan()


# json.dumps writes inf as `Infinity`, which json.loads reads back as a float.
@pytest.mark.parametrize("count", ["1.5", None, [1], float("inf"), float("nan")])
def test_unusable_staffing_count_pauses_and_keeps_previous_staffing(
    initialized_orchestrator, monkeypatch, count
):
    previous = {"rd": {"junior": 1}, "qa": {"junior": 1}}
    initialized_orchestrator.state["staffing"] = previous

    _plan(
        initialized_orchestrator,
        monkeypatch,
        {"rd": {"junior": count}, "qa": {"junior": 1}},
    )

    state = initialized_orchestrator.state
    assert state["state"] == "WAITING_FOR_OWNER"
    assert state["human_review_source"] == "Manager"
    assert state["human_review_details"].startswith("Invalid implementation plan:")
    assert state["staffing"] == previous


def test_float_staffing_counts_are_saved_as_ints(initialized_orchestrator, monkeypatch):
    _plan(
        initialized_orchestrator,
        monkeypatch,
        {"rd": {"junior": 1.0}, "qa": {"junior": 1.0}},
    )

    staffing = initialized_orchestrator.state["staffing"]
    assert initialized_orchestrator.state["state"] == "REVIEWING_PLAN"
    assert [type(staffing[role]["junior"]) for role in ("rd", "qa")] == [int, int]
