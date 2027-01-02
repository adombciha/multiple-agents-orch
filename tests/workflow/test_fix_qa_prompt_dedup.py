"""FIX-QA prompts carry the test output once, not again from test_results.txt (#209)."""

from unittest.mock import Mock

import pytest

from orchestrator.roles.qa import qa_test_excerpt
from tests.workflow.test_orchestrator import approve_test_implementation
from tests.workflow.test_replan_resets_plan_revisions_edges import (
    _setup_workspace_files,
)

STUB = "The test output is already included in the task description above."
LARGE_OUTPUT = (
    "padding line\n" * 400 + "FAILED test_a.py::t - UNIQUE_BOOM\nE   assert 1 == 2\n"
)


def _fix_qa_description(output):
    return (
        "Fix QA verification issues.\nTest exit code: 1\nTest output:\n"
        + qa_test_excerpt(output)
        + "\nRepair the failures shown in the raw test output."
    )


def _results(output):
    return f"Command: pytest -q\nExit Code: 1\nOutput:\n{output}"


def _developer_prompt(app, monkeypatch, description, results, task_id, **extra):
    _setup_workspace_files(app)
    app.state.update(
        state="IMPLEMENTING",
        code_revisions=1,
        tasks=[
            {
                "id": task_id,
                "description": description,
                "target_files": ["app.py"],
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
                "output_contract": {"format": "file_blocks"},
                **extra,
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    app.qa_report_path.write_text("QA_STATUS: FAILED\nQA_MARKER", encoding="utf-8")
    app.test_results_path.write_text(results, encoding="utf-8")
    call = Mock(return_value="[FILE_START: app.py]\nvalue = 2\n[FILE_END: app.py]")
    monkeypatch.setattr(app, "call_agent", call)
    approve_test_implementation(app)
    app.step_implementing()
    return call.call_args.args[1]


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_fix_qa_prompt_contains_test_output_once(
    initialized_orchestrator, monkeypatch, newline
):
    app = initialized_orchestrator
    output = f"TEST_OUTPUT_MARKER boom{newline}second line"
    prompt = _developer_prompt(
        app,
        monkeypatch,
        _fix_qa_description(output),
        _results(output),
        "FIX-QA-1",
    )

    assert prompt.count("TEST_OUTPUT_MARKER") == 1
    assert "Command: pytest -q\n" + STUB in prompt
    assert str(app.test_results_path) in prompt
    assert "--- QA Feedback" in prompt and "QA_MARKER" in prompt


def test_fix_qa_prompt_with_large_output_is_not_repeated(
    initialized_orchestrator, monkeypatch
):
    prompt = _developer_prompt(
        initialized_orchestrator,
        monkeypatch,
        _fix_qa_description(LARGE_OUTPUT),
        _results(LARGE_OUTPUT),
        "FIX-QA-1",
    )

    assert prompt.count("[TRUNCATED TEST OUTPUT") == 1
    assert STUB in prompt


def test_fix_qa_with_stale_description_keeps_full_test_results(
    initialized_orchestrator, monkeypatch
):
    prompt = _developer_prompt(
        initialized_orchestrator,
        monkeypatch,
        _fix_qa_description("OLD_MARKER boom"),
        _results("NEW_MARKER boom"),
        "FIX-QA-1",
    )

    assert "NEW_MARKER" in prompt
    assert "--- Test Results" in prompt and STUB not in prompt


def test_implementation_scope_without_output_keeps_full_test_results(
    initialized_orchestrator, monkeypatch
):
    output = "TEST_OUTPUT_MARKER boom"
    prompt = _developer_prompt(
        initialized_orchestrator,
        monkeypatch,
        _fix_qa_description(output),
        _results(output),
        "FIX-QA-1",
        implementation_scope="Fix app.py only.",
    )

    assert prompt.count("TEST_OUTPUT_MARKER") == 1
    assert _results(output) in prompt and STUB not in prompt


@pytest.mark.parametrize("task_id", ["FIX-REV-1", "HUMAN-REVIEW-1"])
def test_other_revision_tasks_keep_test_results(
    initialized_orchestrator, monkeypatch, task_id
):
    prompt = _developer_prompt(
        initialized_orchestrator,
        monkeypatch,
        "Fix app.py",
        _results("TEST_OUTPUT_MARKER boom"),
        task_id,
    )

    assert "--- Test Results" in prompt
    assert prompt.count("TEST_OUTPUT_MARKER") == 1


def test_missing_output_section_keeps_full_block(initialized_orchestrator, monkeypatch):
    prompt = _developer_prompt(
        initialized_orchestrator,
        monkeypatch,
        "Fix app.py",
        "PROGRESS_ONLY_MARKER",
        "FIX-QA-1",
    )

    assert "PROGRESS_ONLY_MARKER" in prompt and STUB not in prompt
