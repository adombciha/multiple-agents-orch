"""The final report and delivery preview carry the test run the program recorded."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.backends import model_calls, vendor_quota
from orchestrator.cli.owner_actions import _deliver_waiting_workflow, apply_continue
from orchestrator.cli.run_lifecycle import clear_run_state
from orchestrator.core import junit_report
from orchestrator.core.errors import ResponseContractError
from orchestrator.delivery import acceptance, verification
from orchestrator.roles.manager import _require_report
from tests.helpers.ai_company import write_ai_company
from tests.workflow.test_workflow_e2e import git

UNCONFIRMED = {"require_delivery_confirmation": False}
XML = """<testsuites><testsuite>
<testcase classname="t" name="a"/><testcase classname="t" name="b"/>
<testcase classname="t" name="c"><failure/></testcase>
<testcase classname="t" name="d"><error/></testcase>
<testcase classname="t" name="e"><skipped/></testcase>
</testsuite></testsuites>"""
COUNTS = {"passed": 2, "failed": 1, "errors": 1, "skipped": 1}
RECORDED = {
    "command": "pytest -q tests",
    "exit_code": 1,
    "tests_executed": True,
    "junit": {"passed": 3, "failed": 1, "errors": 0, "skipped": 0},
    "files": {},
}


def _run_qa(app, monkeypatch, xml_text, status="FAILED"):
    def run_command(cmd, **kwargs):
        if xml_text is not None:
            (app.ai_dir / "junit.xml").write_text(xml_text, encoding="utf-8")
        return 1, "output"

    # This suite may itself run under QA, which sets PYTEST_ADDOPTS with --junitxml.
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    report = json.dumps(
        {
            "status": status,
            "summary": "Checked.",
            "findings": [],
            "dependency_install_needed": None,
            "test_command_suggestion": None,
        }
    )
    app.config["test_command"] = "pytest -q"
    monkeypatch.setattr(app, "run_command", Mock(side_effect=run_command))
    monkeypatch.setattr(app, "call_agent", Mock(return_value=report))
    app.step_testing()


def test_qa_records_command_exit_code_and_junit_counts(qa_app, monkeypatch):
    _run_qa(qa_app, monkeypatch, XML)

    recorded = qa_app.state["test_run"]
    assert recorded["command"] == "pytest -q"
    assert recorded["exit_code"] == 1
    assert recorded["tests_executed"] is True
    assert recorded["junit"] == COUNTS
    assert recorded["files"] == {"app.py": None}
    results = qa_app.test_results_path.read_text(encoding="utf-8")
    assert results.startswith("Command: pytest -q\nExit Code: 1\nOutput:\n")
    assert results.endswith("\noutput")


@pytest.mark.parametrize("xml_text", [None, "<testsuite"])
def test_qa_records_no_counts_without_a_readable_report(qa_app, monkeypatch, xml_text):
    _run_qa(qa_app, monkeypatch, xml_text)

    assert qa_app.state["test_run"]["junit"] is None


def test_markdown_only_run_says_no_test_command_ran(qa_app, monkeypatch):
    qa_app.state["tasks"][0]["target_files"] = ["README.md"]
    (qa_app.workspace / "README.md").write_text("# Title\n", encoding="utf-8")
    (qa_app.ai_dir / "junit.xml").write_text(XML, encoding="utf-8")

    _run_qa(qa_app, monkeypatch, None, status="PASSED")

    assert qa_app.state["test_run"]["tests_executed"] is False
    assert qa_app.state["test_run"]["junit"] is None
    assert "No test command was run" in verification.render_test_run(qa_app)


def _app(root, **state):
    write_ai_company(
        root,
        config_overrides=UNCONFIRMED,
        state_overrides={
            "state": "REVIEWING_CODE",
            "workflow_mode": "delivery",
            "run_id": "run-1",
            **state,
        },
    )
    app = AgentOrchestrator(root)
    app.load_config_and_state()
    app.request_path.write_text("request", encoding="utf-8")
    app.requirements_path.write_text("requirements", encoding="utf-8")
    app.plan_path.write_text("plan", encoding="utf-8")
    app.test_results_path.write_text("1 failed", encoding="utf-8")
    return app


def _model(app, monkeypatch, report):
    """Route through real model_calls with a fake codex adapter."""
    app.config["ollama_router_enabled"] = False
    for role in ("reviewer", "manager", "assistant"):
        app.config["role_model_routes"][role] = [["codex", "auto"]]
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    prompts = []

    def reply(*args, **kwargs):
        role = kwargs["role"]
        if role == "reviewer":
            return json.dumps(
                {"status": "APPROVED", "feedback": [], "process_feedback": []}
            )
        if role == "manager":
            prompts.append(kwargs["prompt"])
            return report["text"]
        return "- Change"

    monkeypatch.setitem(model_calls.ADAPTERS, "codex", reply)
    return prompts


def test_final_report_contains_the_recorded_test_run(tmp_path, no_git, monkeypatch):
    app = _app(tmp_path, test_run=RECORDED)
    prompts = _model(app, monkeypatch, {"text": "All 999 tests passed"})

    app.run_to_end()

    report = app.final_report_path.read_text(encoding="utf-8")
    assert report.startswith("All 999 tests passed\n\n## Test Run (recorded by")
    for fact in ("    pytest -q tests\n", "Exit code: 1", "3 passed, 1 failed"):
        assert fact in report
        assert fact in prompts[0]
    assert "We have successfully completed the tasks" not in prompts[0]
    assert app.state["delivery"]["delivered"] is True


@pytest.mark.parametrize("empty", ["", " \n"])
def test_empty_report_is_not_written_or_delivered(tmp_path, no_git, monkeypatch, empty):
    app = _app(
        tmp_path,
        state="WAITING_FOR_DELIVERY",
        delivery={"delivered": False, "report_done": False},
    )
    report = {"text": empty}
    _model(app, monkeypatch, report)

    app.run_to_end()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "WAITING_FOR_DELIVERY"
    assert not app.final_report_path.exists()
    assert not app.state.get("delivery_artifacts_prepared")
    assert not app.state["delivery"]["delivered"]

    report["text"] = "Report"
    assert apply_continue(app) is True
    app.run_to_end()

    assert app.state["delivery"]["delivered"] is True
    assert app.final_report_path.read_text(encoding="utf-8").startswith("Report")


def test_deliver_reports_an_empty_report(tmp_path, no_git, monkeypatch):
    app = _app(
        tmp_path,
        state="WAITING_FOR_DELIVERY",
        delivery={"delivered": False, "report_done": False},
    )
    _model(app, monkeypatch, {"text": ""})

    assert _deliver_waiting_workflow(app, None) == 1
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert not app.final_report_path.exists()


@pytest.fixture
def git_app(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "requests.sessions.Session.request",
        Mock(side_effect=AssertionError("Unexpected network")),
    )
    git(tmp_path, "init", "-b", "master")
    git(tmp_path, "config", "user.name", "Offline Test")
    git(tmp_path, "config", "user.email", "offline@example.com")
    (tmp_path / ".gitignore").write_text(".ai-company*\nbrain.db*\n")
    (tmp_path / "answer.py").write_text("ANSWER = 1\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "baseline")
    app = AgentOrchestrator(tmp_path)
    app.init_project()
    worktree = str(app.ai_dir / "worktree")
    git(tmp_path, "worktree", "add", "-b", "ai-feature-branch", worktree)
    app.state.update(state="WAITING_FOR_DELIVERY")
    return app


def test_preview_contains_the_recorded_test_run(git_app):
    target = git_app.agent_workspace() / "answer.py"
    target.write_text("ANSWER = 2\n")
    (git_app.ai_dir / "junit.xml").write_text(XML, encoding="utf-8")
    verification.record_run(git_app, "pytest -q", 0, "ok", ["answer.py"], False)

    recorded = git_app._build_delivery_preview("merge")["test_run"]

    assert recorded["command"] == "pytest -q"
    assert recorded["exit_code"] == 0
    assert recorded["junit"] == COUNTS
    assert recorded["changed_since_test"] == []
    assert recorded["revision"]

    target.write_text("ANSWER = 3\n")
    changed = git_app._build_delivery_preview("merge")["test_run"]
    assert changed["changed_since_test"] == ["answer.py"]


def test_non_git_preview_contains_the_recorded_test_run(tmp_path, no_git, monkeypatch):
    app = _app(tmp_path, test_run=RECORDED, acceptance_criteria=[{"id": "AC-01"}])
    monkeypatch.setattr(acceptance, "preview_rows", Mock(return_value=("rev", [])))

    preview = app._build_delivery_preview("confirm_without_merge")

    assert preview["test_run"]["exit_code"] == 1


def test_missing_test_run_is_stated(tmp_path, no_git):
    app = _app(tmp_path)

    assert app._preview_state_fields()["test_run"] is None
    assert "No test run was recorded for this run." in verification.render_test_run(app)


@pytest.mark.parametrize("reason", ["reject", "reset"])
def test_reset_and_reject_drop_the_test_run(tmp_path, no_git, reason):
    app = _app(tmp_path, test_run=RECORDED)

    clear_run_state(app, "PLANNING", discard_worktree=True, reason=reason)

    assert "test_run" not in app.state


def test_outcome_counts_precedence_and_empty_suite(tmp_path, no_git):
    precedence_xml = tmp_path / "precedence.xml"
    precedence_xml.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="t" name="err_and_fail"><failure/><error/></testcase>'
        '<testcase classname="t" name="fail_and_skip"><failure/><skipped/></testcase>'
        '<testcase classname="t" name="ok"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    assert junit_report.outcome_counts(precedence_xml) == {
        "passed": 1,
        "failed": 1,
        "errors": 1,
        "skipped": 0,
    }

    empty_xml = tmp_path / "empty.xml"
    empty_xml.write_text("<testsuites><testsuite/></testsuites>", encoding="utf-8")
    empty_counts = junit_report.outcome_counts(empty_xml)
    assert empty_counts == {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}

    app = _app(
        tmp_path,
        test_run={
            "command": "pytest -q",
            "exit_code": 5,
            "tests_executed": True,
            "junit": empty_counts,
            "files": {},
        },
    )
    rendered = verification.render_test_run(app)
    assert "0 passed, 0 failed, 0 errors, 0 skipped" in rendered
    assert "not available" not in rendered


def test_qa_exit_127_records_test_run_before_pausing(qa_app, monkeypatch):
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    qa_app.config["test_command"] = "missing-test-runner"
    monkeypatch.setattr(
        qa_app, "run_command", Mock(return_value=(127, "command not found"))
    )
    qa_app.step_testing()

    assert qa_app.state["state"] == "WAITING_FOR_OWNER"
    recorded = qa_app.state["test_run"]
    assert recorded["command"] == "missing-test-runner"
    assert recorded["exit_code"] == 127
    assert recorded["tests_executed"] is True
    assert recorded["junit"] is None
    saved = json.loads(qa_app.state_path.read_text(encoding="utf-8"))
    assert saved["test_run"]["exit_code"] == 127


def test_render_test_run_indents_multiline_and_backtick_command_and_lists_changes(
    tmp_path, no_git
):
    app = _app(tmp_path)
    existing = app.agent_workspace() / "b.py"
    existing.write_text("x = 1\n", encoding="utf-8")
    command = "pytest -k `foo`\npytest -q tests"
    verification.record_run(app, command, 0, "ok", ["b.py", "a.py"], False)

    # Delete a previously existing target and create a previously absent target.
    existing.unlink()
    (app.agent_workspace() / "a.py").write_text("y = 2\n", encoding="utf-8")

    summary = verification.test_run_summary(app)
    assert summary["changed_since_test"] == ["a.py", "b.py"]
    assert summary["junit"] is None

    rendered = verification.render_test_run(app)
    assert "    pytest -k `foo`\n    pytest -q tests\n" in rendered
    assert "JUnit counts (last pytest run in the command): not available" in rendered
    assert "Target files changed since the tests: a.py, b.py" in rendered


def test_empty_report_falls_back_to_next_configured_manager_route(
    tmp_path, no_git, monkeypatch
):
    with pytest.raises(ResponseContractError) as exc_info:
        _require_report("   ")
    message = str(exc_info.value).lower()
    for cli_cmd in ("continue", "deliver", "orchestrator.py"):
        assert cli_cmd not in message

    app = _app(
        tmp_path,
        state="WAITING_FOR_DELIVERY",
        delivery={"delivered": False, "report_done": False},
        test_run=RECORDED,
    )
    app.config["role_model_routes"] = {
        "manager": [["codex", "m1"], ["agy", "m2"]],
    }
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    codex_mock = Mock(return_value="")
    agy_mock = Mock(return_value="## Outcome\nRecovered report.")
    monkeypatch.setattr(app, "call_codex", codex_mock)
    monkeypatch.setattr(app, "call_agy", agy_mock)
    monkeypatch.setattr(
        app.assistant, "generate_meeting_memory", Mock(return_value="memory")
    )
    monkeypatch.setattr(
        app.assistant, "generate_changelog", Mock(return_value="- Change")
    )

    app.step_waiting_for_delivery()

    assert codex_mock.call_count == 1
    assert agy_mock.call_count == 1
    report = app.final_report_path.read_text(encoding="utf-8")
    assert report.startswith("## Outcome\nRecovered report.\n\n## Test Run (")
    assert "Exit code: 1" in report
    assert app.state["delivery"]["delivered"] is True


def test_step_completed_appends_test_run_and_rejects_empty_report(
    tmp_path, no_git, monkeypatch
):
    app = _app(
        tmp_path,
        state="COMPLETED",
        delivery={"delivered": False, "report_done": False},
        test_run=RECORDED,
    )
    report = {"text": " \n"}
    _model(app, monkeypatch, report)

    with pytest.raises(ResponseContractError):
        app.step_completed()

    assert not app.final_report_path.exists()
    assert app.state["delivery"]["report_done"] is False
    assert app.state["delivery"]["delivered"] is False

    report["text"] = "## Outcome\nCompleted with recorded failure."
    app.step_completed()

    written = app.final_report_path.read_text(encoding="utf-8")
    assert written.startswith("## Outcome\nCompleted with recorded failure.\n\n## Test")
    assert "Exit code: 1" in written
    assert app.state["delivery"]["report_done"] is True
    assert app.state["delivery"]["delivered"] is True


def test_preview_invalidated_by_post_test_edit_and_pre_upgrade_preview(git_app):
    target = git_app.agent_workspace() / "answer.py"
    target.write_text("ANSWER = 2\n")
    verification.record_run(git_app, "pytest -q", 0, "ok", ["answer.py"], False)
    git_app.state["delivery_artifacts_prepared"] = True

    first = git_app.present_delivery_preview()
    assert first["test_run"]["changed_since_test"] == []
    assert git_app.validate_delivery_preview() is True

    # Simulate a preview stored before the upgrade (missing "test_run"): must be re-reviewed.
    legacy_preview = dict(first)
    legacy_preview.pop("test_run")
    git_app.state["delivery_preview"] = legacy_preview
    git_app.save_state()
    with pytest.raises(RuntimeError, match="changed since delivery preview"):
        git_app.validate_delivery_preview()

    # Re-presenting after an edit refreshes changed_since_test and resets presentation.
    git_app.state["delivery_preview"] = first
    git_app.state["delivery_preview_presented"] = True
    target.write_text("ANSWER = 3\n")
    refreshed = git_app.get_delivery_preview()
    assert refreshed["test_run"]["changed_since_test"] == ["answer.py"]
    assert git_app.state["delivery_preview_presented"] is False


def test_pre_upgrade_run_without_test_run_is_deliverable(tmp_path, no_git, monkeypatch):
    app = _app(
        tmp_path,
        state="WAITING_FOR_DELIVERY",
        delivery={"delivered": False, "report_done": False},
    )
    assert "test_run" not in app.state
    _model(app, monkeypatch, {"text": "## Outcome\nLegacy run delivered."})

    app.run_to_end()

    assert app.state["delivery"]["delivered"] is True
    written = app.final_report_path.read_text(encoding="utf-8")
    assert written.startswith("## Outcome\nLegacy run delivered.\n\n## Test Run (")
    assert "No test run was recorded for this run." in written
