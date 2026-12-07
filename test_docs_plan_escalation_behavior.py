"""Check the documented re-plan step against the docs and the real code."""

from pathlib import Path
import re

import pytest

REPO_ROOT = Path(__file__).resolve().parent
STAGES = {"IMPLEMENTING", "TESTING", "REVIEWING_CODE"}


def _lines(*parts):
    return REPO_ROOT.joinpath(*parts).read_text(encoding="utf-8").splitlines()


def test_fsm_shows_owner_pause_after_replans_for_every_stage():
    lines = _lines("docs", "workflow-fsm.md")

    for stage in STAGES:
        prefix = f"{stage} --> WAITING_FOR_OWNER: "
        labels = [line.strip() for line in lines if line.strip().startswith(prefix)]
        assert any("re-plans exhausted" in label for label in labels), stage


def test_architect_row_does_not_promise_a_replan():
    [row] = [line for line in _lines("README.md") if line.startswith("| Architect")]

    assert "WAITING_FOR_OWNER" in row
    assert "DEVELOPING_PLAN" not in row
    assert "max_plan_escalations" not in row


def test_config_row_belongs_to_the_config_table():
    lines = _lines("README.md")
    [index] = [
        i for i, line in enumerate(lines) if line.startswith("| `max_plan_escalations`")
    ]

    assert lines[index - 1].startswith("| `test_command`, `max_revisions`")
    assert lines[index + 1].startswith("| `backends`")


@pytest.mark.parametrize(
    ("source", "resume_state", "pass_state"),
    [
        ("Developer", "IMPLEMENTING", "IMPLEMENTING"),
        ("QA", "IMPLEMENTING", "REVIEWING_CODE"),
        ("Reviewer", "IMPLEMENTING", "IMPLEMENTING"),
    ],
)
@pytest.mark.parametrize("budget", [0, 2])
def test_owner_review_starts_only_after_the_configured_replans(
    initialized_orchestrator, source, resume_state, pass_state, budget
):
    app = initialized_orchestrator
    app.config["max_plan_escalations"] = budget

    for used in range(1, budget + 1):
        app.state["code_revisions"] = 2
        assert app.escalate_to_replan_or_pause(
            source, "failed", resume_state, pass_state
        )
        assert app.state["state"] == "DEVELOPING_PLAN"
        assert app.state["code_revisions"] == 0
        assert app.state["plan_escalations"] == used

    assert not app.escalate_to_replan_or_pause(
        source, "failed", resume_state, pass_state
    )
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state.get("plan_escalations", 0) == budget
