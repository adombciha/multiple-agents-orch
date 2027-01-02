"""Edge and integration tests for FIX-QA prompt test-output deduplication (#209)."""

from __future__ import annotations

import json
from unittest.mock import Mock

from orchestrator import AgentOrchestrator
from orchestrator.roles.qa import qa_test_excerpt
from tests.workflow.test_fix_qa_prompt_dedup import (
    STUB,
    _developer_prompt,
    _fix_qa_description,
    _results,
)
from tests.workflow.test_orchestrator import approve_test_implementation
from tests.workflow.test_replan_resets_plan_revisions_edges import (
    _setup_workspace_files,
)


def test_empty_output_section_keeps_full_test_results_block(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    prompt = _developer_prompt(
        app,
        monkeypatch,
        _fix_qa_description(""),
        _results(""),
        "FIX-QA-1",
    )

    assert f"--- Test Results (full record: {app.test_results_path}) ---" in prompt
    assert "Command: pytest -q\nExit Code: 1\nOutput:" in prompt
    assert STUB not in prompt


def test_split_fix_qa_children_each_deduplicate_test_results(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    (app.workspace / "a.py").write_text("a = 1\n", encoding="utf-8")
    (app.workspace / "b.py").write_text("b = 1\n", encoding="utf-8")
    output = "SPLIT_OUTPUT_MARKER\nFAILED test_split.py::test_both"
    app.state.update(
        state="IMPLEMENTING",
        code_revisions=1,
        tasks=[
            {
                "id": "FIX-QA-1",
                "description": _fix_qa_description(output),
                "target_files": ["a.py", "b.py"],
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
                "output_contract": {"format": "file_blocks"},
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    app.qa_report_path.write_text("QA_STATUS: FAILED\nQA_MARKER", encoding="utf-8")
    app.test_results_path.write_text(_results(output), encoding="utf-8")

    prompts = []

    def fake_call_agent(_role, prompt, *_args, **_kwargs):
        prompts.append(prompt)
        target = "a.py" if 'Exclusive writable files: ["a.py"]' in prompt else "b.py"
        return f"[FILE_START: {target}]\nvalue = 2\n[FILE_END: {target}]"

    monkeypatch.setattr(app, "call_agent", fake_call_agent)
    approve_test_implementation(app)
    app.step_implementing()

    assert len(prompts) == 2
    for prompt in prompts:
        assert prompt.count("SPLIT_OUTPUT_MARKER") == 1
        assert "Command: pytest -q\n" + STUB in prompt
        assert str(app.test_results_path) in prompt
        assert "Exit Code: 1\nOutput:\n" not in prompt


def test_revision_feedback_preserves_block_order_headers_and_2400_limits(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    qa_text = "QA_HEAD_MARKER\n" + ("q" * 3000) + "\nQA_TAIL_MARKER"
    review_text = "REV_HEAD_MARKER\n" + ("r" * 3000) + "\nREV_TAIL_MARKER"
    output = "TEST_OUTPUT_MARKER boom"
    _setup_workspace_files(app)
    app.state.update(
        state="IMPLEMENTING",
        code_revisions=1,
        tasks=[
            {
                "id": "FIX-QA-1",
                "description": _fix_qa_description(output),
                "target_files": ["app.py"],
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
                "output_contract": {"format": "file_blocks"},
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    app.qa_report_path.write_text(qa_text, encoding="utf-8")
    app.test_results_path.write_text(_results(output), encoding="utf-8")
    app.reviewer_output_path.write_text(review_text, encoding="utf-8")

    call = Mock(return_value="[FILE_START: app.py]\nvalue = 2\n[FILE_END: app.py]")
    monkeypatch.setattr(app, "call_agent", call)
    approve_test_implementation(app)
    app.step_implementing()
    prompt = call.call_args.args[1]

    qa_hdr = f"--- QA Feedback (full record: {app.qa_report_path}) ---"
    test_hdr = f"--- Test Results (full record: {app.test_results_path}) ---"
    rev_hdr = f"--- Code Review Feedback (full record: {app.reviewer_output_path}) ---"
    assert qa_hdr in prompt and test_hdr in prompt and rev_hdr in prompt
    assert prompt.index(qa_hdr) < prompt.index(test_hdr) < prompt.index(rev_hdr)
    assert "QA_HEAD_MARKER" in prompt and "QA_TAIL_MARKER" in prompt
    assert "REV_HEAD_MARKER" in prompt and "REV_TAIL_MARKER" in prompt
    assert "[TRUNCATED: excerpt only; omitted content is not verified.]" in prompt
    assert STUB in prompt
    assert prompt.count("TEST_OUTPUT_MARKER") == 1


def test_output_containing_literal_output_marker_still_deduplicates(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    output = "before\nOutput:\nINNER_OUTPUT_MARKER\nafter"
    prompt = _developer_prompt(
        app,
        monkeypatch,
        _fix_qa_description(output),
        _results(output),
        "FIX-QA-1",
    )

    assert prompt.count("INNER_OUTPUT_MARKER") == 1
    assert "Command: pytest -q\n" + STUB in prompt


def test_non_matching_crlf_test_results_normalizes_line_endings_in_full_block(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    results = "Command: pytest -q\r\nExit Code: 1\r\nOutput:\r\nLINE_ONE\r\nLINE_TWO\rLINE_THREE"
    prompt = _developer_prompt(
        app,
        monkeypatch,
        "Fix app.py",
        results,
        "FIX-REV-1",
    )

    assert STUB not in prompt
    assert "LINE_ONE\nLINE_TWO\nLINE_THREE" in prompt
    assert "\r" not in prompt


def test_implementation_scope_containing_excerpt_deduplicates(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    output = "SCOPE_OUTPUT_MARKER boom"
    prompt = _developer_prompt(
        app,
        monkeypatch,
        "Fix app.py",
        _results(output),
        "FIX-QA-1",
        implementation_scope=f"Repair failure:\n{qa_test_excerpt(output)}",
    )

    assert prompt.count("SCOPE_OUTPUT_MARKER") == 1
    assert "Command: pytest -q\n" + STUB in prompt


def test_code_revisions_zero_omits_revision_feedback_even_with_files(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    app.state.update(
        state="IMPLEMENTING",
        code_revisions=0,
        tasks=[
            {
                "id": "T-1",
                "description": "Implement app.py",
                "target_files": ["app.py"],
                "status": "pending",
                "rd_level": "senior",
                "qa_level": "senior",
                "output_contract": {"format": "file_blocks"},
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    app.qa_report_path.write_text("STALE_QA_MARKER", encoding="utf-8")
    app.test_results_path.write_text(_results("STALE_TEST_MARKER"), encoding="utf-8")
    app.reviewer_output_path.write_text("STALE_REVIEW_MARKER", encoding="utf-8")

    call = Mock(return_value="[FILE_START: app.py]\nvalue = 2\n[FILE_END: app.py]")
    monkeypatch.setattr(app, "call_agent", call)
    approve_test_implementation(app)
    app.step_implementing()
    prompt = call.call_args.args[1]

    assert "--- QA Feedback" not in prompt
    assert "--- Test Results" not in prompt
    assert "--- Code Review Feedback" not in prompt
    assert STUB not in prompt
    assert "STALE_TEST_MARKER" not in prompt


def test_qa_step_testing_to_developer_step_implementing_round_trip(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_workspace_files(app)
    large_crlf_output = (
        "padding line\r\n" * 400
        + "FAILED test_a.py::t - ROUNDTRIP_BOOM\r\nE   assert 1 == 2\r\n"
    )
    app.state.update(
        state="TESTING",
        code_revisions=0,
        tasks=[
            {
                "id": "T-1",
                "description": "Implement app.py",
                "target_files": ["app.py"],
                "status": "completed",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        staffing={"rd": {"senior": 1}, "qa": {"senior": 1}},
    )
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, large_crlf_output)))
    monkeypatch.setattr(
        app,
        "call_agent",
        Mock(
            return_value=json.dumps(
                {
                    "status": "FAILED",
                    "summary": "Tests failed.",
                    "findings": [],
                    "dependency_install_needed": None,
                    "test_command_suggestion": None,
                }
            )
        ),
    )
    monkeypatch.setattr(app, "escalate_developer_backend", Mock())

    app.step_testing()

    assert app.state["state"] == "IMPLEMENTING"
    assert app.state["code_revisions"] == 1
    assert app.state["tasks"][-1]["id"] == "FIX-QA-1"

    # Reload from state.json to verify JSON round-trip preserves CRLF excerpts.
    reloaded = AgentOrchestrator(app.workspace)
    reloaded.load_config_and_state()
    dev_call = Mock(return_value="[FILE_START: app.py]\nvalue = 2\n[FILE_END: app.py]")
    monkeypatch.setattr(reloaded, "call_agent", dev_call)
    approve_test_implementation(reloaded)
    reloaded.step_implementing()

    prompt = dev_call.call_args.args[1]
    assert prompt.count("[TRUNCATED TEST OUTPUT") == 1
    assert "ROUNDTRIP_BOOM" in prompt
    assert f"--- Test Results (full record: {reloaded.test_results_path}) ---" in prompt
    assert STUB in prompt
    assert "Exit Code: 1\nOutput:\n" not in prompt
