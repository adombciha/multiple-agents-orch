"""Research mode: Sales/RA tracks are the requested work, not optional extras."""

import json
import sys
from unittest.mock import Mock

import pytest

from orchestrator.cli import main
from orchestrator.core.errors import ModelCallCancelled
from orchestrator.core.state import AgentOrchestrator
from tests.helpers.ai_company import write_ai_company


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


def test_research_pauses_when_first_track_fails_and_later_track_succeeds(research):
    app, failing, calls = research
    failing.add("sales")

    app.run_to_end()

    assert_paused(app, calls, ["sales"])
    assert "Human Review Report" in app.human_report_path.read_text(encoding="utf-8")


def test_step_and_cli_surface_runtime_error_without_writing_report(
    research, monkeypatch, capsys
):
    app, failing, calls = research
    failing.add("sales")

    with pytest.raises(RuntimeError) as exc_info:
        app.step()

    assert "sales" in str(exc_info.value)
    assert "assistant" not in [role for role, _ in calls]
    assert not app.human_report_path.exists()
    assert not app.meeting_memory_path.exists()
    assert app.read_state_snapshot()["state"] == "RESEARCHING"

    def cli_call_agent(self, role, prompt, *args, **kwargs):
        if role == "ra":
            raise RuntimeError("All configured routes failed for ra")
        return f"report from {role}"

    monkeypatch.setattr(AgentOrchestrator, "call_agent", cli_call_agent)
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "step"])

    exit_code = main.main()

    captured = capsys.readouterr()
    combined = f"{captured.out}\n{captured.err}"
    assert exit_code == 1
    assert "ra" in combined
    assert "Traceback" not in combined
    assert not app.human_report_path.exists()


def test_research_pauses_when_no_track_produces_a_report(research):
    app, _, calls = research
    app.load_config_and_state()
    app.state["specialists"] = [{"role": "unknown", "reason": "ignored"}]
    app.save_state()

    app.run_to_end()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "RESEARCHING"
    assert app.state["human_review_source"] == "Orchestrator"
    assert app.state["human_review_details"]
    assert calls == []
    assert not app.meeting_memory_path.exists()
    assert "Human Review Report" in app.human_report_path.read_text(encoding="utf-8")


def test_research_runs_tracks_when_request_says_readme_and_must_not_modify(research):
    app, _, calls = research
    app.request_path.write_text(
        "研究台灣電子發票法規與市場；這是研究任務，不得修改任何檔案。可參考專案 README。",
        encoding="utf-8",
    )

    app.run_to_end()

    roles = {role for role, _ in calls}
    assert app.state["state"] == "COMPLETED"
    assert {"sales", "ra"} <= roles
    assert "assistant" in roles
    assert app.meeting_memory_path.exists()


def test_consult_specialists_keeps_readme_only_shortcut_outside_research(research):
    app, _, calls = research
    app.load_config_and_state()
    app.state["workflow_mode"] = "delivery"
    app.request_path.write_text(
        "研究台灣電子發票法規與市場；不得修改任何檔案。可參考專案 README。",
        encoding="utf-8",
    )

    notes = app.consult_specialists("req", "plan")

    assert notes == ""
    assert calls == []


@pytest.mark.parametrize(
    "marker",
    ["Only Modify", "ONLY ALLOWED", "Must Not Modify", "僅允許", "不得修改"],
)
@pytest.mark.parametrize("source", ["request_path", "requirements_path"])
def test_research_readme_scope_never_hides_a_failing_track(research, marker, source):
    app, failing, calls = research
    getattr(app, source).write_text(f"README: {marker}", encoding="utf-8")
    failing.add("ra")

    app.run_to_end()

    assert {"sales", "ra"} <= {role for role, _ in calls}
    assert_paused(app, calls, ["ra"])


@pytest.mark.parametrize("source", ["requirements", "plan"])
def test_state_without_workflow_mode_keeps_readme_only_shortcut(research, source):
    app, _, calls = research
    app.load_config_and_state()
    app.state.pop("workflow_mode", None)
    scope = {"requirements": "req", "plan": "plan"}
    scope[source] = "README: must not modify other files"

    notes = app.consult_specialists(**scope)

    assert notes == ""
    assert calls == []


def test_research_completes_when_track_returns_empty_string(research, monkeypatch):
    app, _, calls = research

    def empty_track_call_agent(role, prompt, *args, **kwargs):
        calls.append((role, prompt))
        if role in {"sales", "ra"}:
            return ""
        return "synthesized report"

    monkeypatch.setattr(app, "call_agent", empty_track_call_agent)

    app.run_to_end()

    assert app.state["state"] == "COMPLETED"
    assert app.human_report_path.read_text(encoding="utf-8") == "synthesized report"
    assert any(role == "assistant" for role, _ in calls)


def test_model_call_cancelled_propagates_and_pauses_as_owner(research, monkeypatch):
    app, _, calls = research
    app.load_config_and_state()
    failures: list[str] = []
    request_pause_on_cancel = False

    def cancel_on_sales(role, prompt, *args, **kwargs):
        calls.append((role, prompt))
        if role == "sales":
            if request_pause_on_cancel:
                app.pause_request_path.write_text('{"source": "cli"}', encoding="utf-8")
            raise ModelCallCancelled("Owner cancelled the current model call.")
        return f"report from {role}"

    monkeypatch.setattr(app, "call_agent", cancel_on_sales)

    with pytest.raises(ModelCallCancelled):
        app.consult_specialists("req", "plan", failures=failures)

    assert failures == []
    assert [role for role, _ in calls] == ["sales"]

    calls.clear()
    request_pause_on_cancel = True
    app.run_to_end()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "RESEARCHING"
    assert app.state["human_review_source"] == "Owner"
    assert [role for role, _ in calls] == ["sales"]
    assert not app.meeting_memory_path.exists()


def test_consult_specialists_collects_role_module_and_empty_message_errors(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["specialists"] = [
        {"role": "devops", "reason": "ci"},
        {"role": "sales", "reason": "market"},
    ]
    monkeypatch.setattr(app.devops, "review", Mock(side_effect=RuntimeError()))
    monkeypatch.setattr(app, "call_agent", Mock(side_effect=ValueError("bad input")))
    failures: list[str] = []

    notes = app.consult_specialists("req", "plan", failures=failures)

    assert notes == ""
    assert failures == ["devops: RuntimeError", "sales: ValueError: bad input"]
    assert app.consult_specialists("req", "plan") == ""


def test_architect_and_reviewer_keep_specialists_optional_on_failure(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.request_path.write_text("Build feature", encoding="utf-8")
    app.requirements_path.write_text("Feature requirements", encoding="utf-8")
    app.plan_path.write_text("Feature plan", encoding="utf-8")
    app.test_results_path.write_text("10 passed", encoding="utf-8")
    app.state["specialists"] = [
        {"role": "devops", "reason": "ci"},
        {"role": "security", "reason": "auth"},
    ]
    monkeypatch.setattr(
        app.devops, "review", Mock(side_effect=RuntimeError("devops down"))
    )

    def fake_call_agent(role, prompt, *args, **kwargs):
        if role == "security":
            raise RuntimeError("security down")
        if role == "architect":
            return json.dumps({"status": "APPROVED", "feedback": []})
        if role == "reviewer":
            return json.dumps(
                {"status": "APPROVED", "feedback": [], "process_feedback": []}
            )
        raise AssertionError(f"Unexpected role {role}")

    monkeypatch.setattr(app, "call_agent", fake_call_agent)

    app.state["state"] = "REVIEWING_PLAN"
    app.save_state()
    app.step()
    assert app.state["state"] == "IMPLEMENTING"

    app.state["state"] = "REVIEWING_CODE"
    app.save_state()
    app.step()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
