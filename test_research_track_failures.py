"""Research mode: Sales/RA tracks are the requested work, not optional extras."""

from unittest.mock import Mock

import pytest

from conftest import write_ai_company
from orchestrator import main
from orchestrator.core.state import AgentOrchestrator


@pytest.fixture
def research(tmp_path, monkeypatch):
    write_ai_company(
        tmp_path,
        state_overrides={
            "state": "RESEARCHING",
            "workflow_mode": "research",
            "research_roles": ["sales", "ra"],
            "specialists": [
                {"role": "sales", "reason": "market"},
                {"role": "ra", "reason": "regs"},
            ],
        },
    )
    monkeypatch.setattr("orchestrator.core.state.subprocess.run", Mock())
    app = AgentOrchestrator(tmp_path)
    app.request_path.write_text("Study the market", encoding="utf-8")
    app.requirements_path.write_text("Market and regulation study", encoding="utf-8")

    failing: set[str] = set()
    calls: list[tuple[str, str]] = []

    def fake_call_agent(role, prompt, *args, **kwargs):
        calls.append((role, prompt))
        if role in failing:
            raise RuntimeError(f"All configured routes failed for {role}")
        return f"report from {role}"

    monkeypatch.setattr(app, "call_agent", fake_call_agent)
    return app, failing, calls


def assert_paused(app, calls, failed_roles):
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "RESEARCHING"
    assert app.state["human_review_source"] == "Orchestrator"
    details = app.state["human_review_details"]
    for role in failed_roles:
        assert f"{role}: " in details
        assert f"All configured routes failed for {role}" in details
    assert "assistant" not in [role for role, _ in calls]
    assert not app.meeting_memory_path.exists()


def test_research_pauses_instead_of_completing_when_every_track_fails(research):
    app, failing, calls = research
    failing.update({"sales", "ra"})

    app.run_to_end()

    assert_paused(app, calls, ["sales", "ra"])


def test_research_pauses_when_one_track_fails(research):
    app, failing, calls = research
    failing.add("ra")

    app.run_to_end()

    assert_paused(app, calls, ["ra"])


def test_research_completes_with_every_track_report(research):
    app, _, calls = research

    app.run_to_end()

    assert app.state["state"] == "COMPLETED"
    assert app.human_report_path.read_text(encoding="utf-8") == "report from assistant"
    prompt = next(prompt for role, prompt in calls if role == "assistant")
    assert "report from sales" in prompt
    assert "report from ra" in prompt


def test_consult_specialists_collects_failures_only_when_asked(research):
    app, failing, _ = research
    failing.add("ra")
    failures: list[str] = []
    app.load_config_and_state()

    notes = app.consult_specialists("req", "plan", failures=failures)

    assert "report from sales" in notes
    assert len(failures) == 1 and failures[0].startswith("ra")
    assert "report from sales" in app.consult_specialists("req", "plan")


def test_continue_after_research_failure_reruns_research(research):
    app, failing, _ = research
    failing.update({"sales", "ra"})
    app.run_to_end()
    failing.clear()

    main.apply_continue(app)
    assert app.state["state"] == "RESEARCHING"
    app.run_to_end()

    assert app.state["state"] == "COMPLETED"
    assert app.human_report_path.read_text(encoding="utf-8") == "report from assistant"
