"""Offline tests for bounded same-route AGY retries after sandbox tool denials."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, cloud_routing
from orchestrator.core.errors import ModelCallCancelled, ResponseContractError
from orchestrator.roles.architect import ARCHITECT_REVIEW_SCHEMA, is_architect_review

DENIED_EVENT = {
    "event": "tool_result",
    "error": "TOOL_ERROR: permission check failed: user denied permission to run command",
}
APPROVED_REVIEW = json.dumps(
    {"status": "APPROVED", "feedback": [], "process_feedback": []}
)
APPROVED_PLAN = json.dumps({"status": "APPROVED", "feedback": []})


def _stream_result(
    response: str | None = "",
    *,
    events: list[dict[str, object]] | None = None,
    status: str = "SUCCESS",
    returncode: int = 0,
    stderr: str = "",
    include_response: bool = True,
    extra_fields: dict[str, object] | None = None,
) -> Mock:
    final: dict[str, object] = {"status": status}
    if include_response:
        final["response"] = response
    if extra_fields:
        final.update(extra_fields)
    lines = [json.dumps(event) for event in (events or [])]
    lines.append(json.dumps({"event": "result", "result": final}))
    return Mock(
        returncode=returncode,
        stdout="\n".join(lines) + "\n",
        stderr=stderr,
    )


def _setup_review_app(app, monkeypatch):
    app.request_path.write_text(
        "Only modify app.py. Run offline tests.", encoding="utf-8"
    )
    app.requirements_path.write_text(
        "Implement app.py with offline tests.", encoding="utf-8"
    )
    app.plan_path.write_text("Implement app.py and run pytest.", encoding="utf-8")
    app.test_results_path.write_text("Exit code: 0\n10 passed\n", encoding="utf-8")
    app.qa_report_path.write_text(
        "QA_STATUS: PASSED\nAll tests passed.\n", encoding="utf-8"
    )
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["reviewer"] = [
        ["agy", "test-model"],
        ["codex", "unused"],
        ["ollama", "auto"],
    ]
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    app.state.update(
        state="REVIEWING_CODE",
        tasks=[{"id": "T1", "target_files": ["app.py"], "status": "completed"}],
    )
    app.save_state()
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    codex = Mock()
    ollama = Mock()
    monkeypatch.setattr(app, "call_codex", codex)
    monkeypatch.setattr(app, "call_agent_ollama_fallback", ollama)
    monkeypatch.setattr("orchestrator.staff.scoring.record_event", Mock())
    return codex, ollama


def _usage_records(app) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in (app.ai_dir / "llm_usage.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]


def test_reviewer_retries_once_after_sandbox_denied_command_and_advances(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    codex, ollama = _setup_review_app(app, monkeypatch)
    run = Mock(
        side_effect=[
            _stream_result("", events=[DENIED_EVENT]),
            _stream_result(APPROVED_REVIEW),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.step()

    assert run.call_count == 2
    codex.assert_not_called()
    ollama.assert_not_called()
    retry_prompt = json.loads(run.call_args_list[1].kwargs["input"])["message"][
        "content"
    ]
    lowered = retry_prompt.lower()
    assert "sandbox" in lowered
    assert "denied" in lowered
    assert "run_command" in retry_prompt
    assert "test_results.txt" in retry_prompt
    assert "json" in lowered
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    saved = json.loads(app.reviewer_output_json_path.read_text(encoding="utf-8"))
    assert saved["status"] == "APPROVED"
    assert saved["reviewed_by"]["backend"] == "agy"
    assert saved["reviewed_by"]["attempts"] == 2
    assert saved["reviewed_by"]["fallback"] is False
    record = _usage_records(app)[-1]
    assert record["success"] is True
    assert record["attempts"] == 2
    diagnostics_dir = app.ai_dir / "diagnostics"
    assert (
        not list(diagnostics_dir.glob("agy-contract-*.json"))
        if diagnostics_dir.exists()
        else True
    )
    policy_dir = app.ai_dir / "agy-policy"
    assert not list(policy_dir.iterdir()) if policy_dir.exists() else True


def test_reviewer_pauses_in_waiting_for_owner_when_denied_tool_retry_also_returns_empty(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    codex, ollama = _setup_review_app(app, monkeypatch)
    empty_denied = _stream_result("", events=[DENIED_EVENT])
    run = Mock(side_effect=[empty_denied, empty_denied, empty_denied])
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.run_to_end()

    assert run.call_count == 2
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "REVIEWING_CODE"
    assert app.state["pass_state"] == "REVIEWING_CODE"
    assert "Strict JSON contract failed" in app.state["human_review_details"]
    assert "empty final response" in app.state["human_review_details"]
    record = _usage_records(app)[-1]
    assert record["success"] is False
    assert record["error_category"] == "contract"
    assert record["attempts"] == 2
    diagnostics = list((app.ai_dir / "diagnostics").glob("agy-contract-*.json"))
    assert len(diagnostics) == 1
    assert diagnostics[0].stat().st_mode & 0o777 == 0o600
    policy_dir = app.ai_dir / "agy-policy"
    assert not list(policy_dir.iterdir()) if policy_dir.exists() else True


def test_denied_tool_with_normal_final_response_does_not_retry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    codex, ollama = _setup_review_app(app, monkeypatch)
    run = Mock(return_value=_stream_result(APPROVED_REVIEW, events=[DENIED_EVENT]))
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.step()

    assert run.call_count == 1
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    saved = json.loads(app.reviewer_output_json_path.read_text(encoding="utf-8"))
    assert saved["reviewed_by"]["attempts"] == 1


@pytest.mark.parametrize(
    "first_result",
    [
        _stream_result(
            "  \n",
            events=[{"event": "tool_result", "error": "permission check failed"}],
        ),
        _stream_result(
            "", events=[{"event": "tool_result", "error": "User Denied Permission"}]
        ),
        _stream_result("", stderr="TOOL_ERROR: permission check failed"),
        _stream_result(
            "", events=[DENIED_EVENT], extra_fields={"structured_output": ""}
        ),
    ],
)
def test_denied_tool_detection_handles_markers_stderr_whitespace_and_empty_structured_output(
    initialized_orchestrator, monkeypatch, first_result
):
    app = initialized_orchestrator
    _setup_review_app(app, monkeypatch)
    run = Mock(side_effect=[first_result, _stream_result(APPROVED_REVIEW)])
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.step()

    assert run.call_count == 2
    assert app.state["state"] == "WAITING_FOR_DELIVERY"


@pytest.mark.parametrize(
    "case,expected_exc",
    [
        ("non_denial_empty", ResponseContractError),
        ("denial_nonempty_invalid_json", ResponseContractError),
        ("denial_nonzero_exit", RuntimeError),
        ("denial_error_status", RuntimeError),
        ("accept_edits_developer", ResponseContractError),
    ],
)
def test_no_retry_for_non_denial_empty_nonempty_invalid_nonzero_exit_error_status_or_accept_edits(
    initialized_orchestrator, monkeypatch, case, expected_exc
):
    app = initialized_orchestrator
    if case == "accept_edits_developer":
        app.state["state"] = "IMPLEMENTING"
        app.state["tasks"] = [{"id": "T1", "target_files": ["app.py"]}]
        app.request_path.write_text(
            "Implement app.py after owner approval.", encoding="utf-8"
        )
        app.plan_path.write_text(
            "Implement app.py using file blocks.", encoding="utf-8"
        )
        app.record_implementation_approval("approve")
        result = _stream_result("", events=[DENIED_EVENT])
        role = "developer_senior"
        schema = None
    else:
        _setup_review_app(app, monkeypatch)
        role = "reviewer"
        schema = {"type": "object"}
        if case == "non_denial_empty":
            result = _stream_result(
                "",
                events=[
                    {"event": "tool_result", "error": "TOOL_ERROR: file not found"}
                ],
            )
        elif case == "denial_nonempty_invalid_json":
            result = _stream_result("I could not run tests", events=[DENIED_EVENT])
        elif case == "denial_nonzero_exit":
            result = _stream_result(
                "", events=[DENIED_EVENT], returncode=1, stderr="boom"
            )
        else:
            result = _stream_result("", events=[DENIED_EVENT], status="ERROR")
    run = Mock(return_value=result)
    monkeypatch.setattr(backends, "run_agy_stream", run)

    with pytest.raises(expected_exc):
        app.call_agy("Task", role=role, model="test-model", response_schema=schema)

    assert run.call_count == 1


def test_non_reviewer_plan_and_structured_calls_retry_with_appropriate_prompt(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "REVIEWING_PLAN"
    run = Mock(
        side_effect=[
            _stream_result("", events=[DENIED_EVENT]),
            _stream_result(APPROVED_PLAN),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    arch_reply = app.call_agy(
        "Review this implementation plan.",
        role="architect",
        model="test-model",
        response_schema=ARCHITECT_REVIEW_SCHEMA,
    )
    assert is_architect_review(arch_reply)
    assert run.call_count == 2
    arch_retry_prompt = json.loads(run.call_args_list[1].kwargs["input"])["message"][
        "content"
    ]
    assert "test_results.txt" not in arch_retry_prompt
    assert "json" in arch_retry_prompt.lower()
    assert "run_command" in arch_retry_prompt

    app.state["state"] = "WAITING_FOR_DELIVERY"
    run_plain = Mock(
        side_effect=[
            _stream_result("", events=[DENIED_EVENT]),
            _stream_result("Final delivery report."),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run_plain)

    plain_reply = app.call_agy(
        "Write the final report.",
        role="manager",
        model="test-model",
    )
    assert plain_reply == "Final delivery report."
    assert run_plain.call_count == 2
    plain_retry_prompt = json.loads(run_plain.call_args_list[1].kwargs["input"])[
        "message"
    ]["content"]
    assert "test_results.txt" not in plain_retry_prompt
    assert "json" not in plain_retry_prompt.lower()
    assert "run_command" in plain_retry_prompt


def test_denied_tool_retry_reuses_resolved_auto_model_and_honors_cancellation(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _setup_review_app(app, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [["agy", "auto:gemini-neon-medium"]]
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    select_model = Mock(return_value="gemini-4-neon-medium")
    resolve_model = Mock(return_value="gemini-4-neon-medium")
    monkeypatch.setattr(cloud_routing, "select_agy_model", select_model)
    monkeypatch.setattr(backends, "resolve_agy_model", resolve_model)
    run = Mock(
        side_effect=[
            _stream_result("", events=[DENIED_EVENT]),
            _stream_result(APPROVED_REVIEW),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.step()

    assert select_model.call_count == 1
    assert run.call_count == 2
    for call in run.call_args_list:
        cmd = call.args[0]
        assert cmd[cmd.index("--model") + 1] == "gemini-4-neon-medium"
    assert app.state["state"] == "WAITING_FOR_DELIVERY"

    # Cancellation during the first call must stop the retry and clean up the policy file.
    app.state["state"] = "REVIEWING_CODE"
    seen_policies: list[Path] = []

    def cancel_on_first(_cmd, **kwargs):
        seen_policies.append(Path(kwargs["env"]["MULTI_AGENTS_POLICY"]))
        app.request_pause(cancel_model=True)
        return _stream_result("", events=[DENIED_EVENT])

    run_cancel = Mock(side_effect=cancel_on_first)
    monkeypatch.setattr(backends, "run_agy_stream", run_cancel)

    with pytest.raises(ModelCallCancelled):
        app.call_agy(
            "Review code.",
            role="reviewer",
            model="test-model",
            response_schema={"type": "object"},
        )

    assert run_cancel.call_count == 1
    assert seen_policies and not seen_policies[0].exists()
    policy_dir = app.ai_dir / "agy-policy"
    assert not list(policy_dir.iterdir()) if policy_dir.exists() else True
