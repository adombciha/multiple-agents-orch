"""Independent edge and error-path tests for bounded same-route AGY denied-tool retry."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends
from orchestrator.cli import owner_actions
from orchestrator.core.errors import ModelCallCancelled, ResponseContractError
from orchestrator.roles.base_agent import is_strict_json_response
from orchestrator.roles.manager import SALES_SELECTION_SCHEMA
from orchestrator.roles.reviewer import REVIEW_SCHEMA

DENIED_EVENT = {
    "event": "tool_result",
    "error": "TOOL_ERROR: permission check failed: user denied permission to run command",
}
APPROVED_REVIEW_DATA = {
    "status": "APPROVED",
    "feedback": [],
    "process_feedback": [],
}
APPROVED_REVIEW = json.dumps(APPROVED_REVIEW_DATA)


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


def test_retry_preserves_original_prompt_command_and_active_policy_file(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "REVIEWING_CODE"
    observed: list[dict[str, object]] = []
    replies = [
        _stream_result("", events=[DENIED_EVENT]),
        _stream_result(APPROVED_REVIEW),
    ]

    def fake_stream(cmd, **kwargs):
        policy_path = Path(kwargs["env"]["MULTI_AGENTS_POLICY"])
        assert policy_path.is_file()
        observed.append(
            {
                "cmd": list(cmd),
                "cwd": kwargs["cwd"],
                "policy_path": policy_path,
                "policy_body": json.loads(policy_path.read_text(encoding="utf-8")),
                "prompt": json.loads(kwargs["input"])["message"]["content"],
            }
        )
        return replies.pop(0)

    monkeypatch.setattr(backends, "run_agy_stream", fake_stream)

    reply = app.call_agy(
        "Review diff for app.py.",
        system_prompt="Follow strict review rules.",
        role="reviewer",
        model="test-model",
        response_schema=REVIEW_SCHEMA,
    )

    assert json.loads(reply) == APPROVED_REVIEW_DATA
    assert len(observed) == 2
    assert observed[0]["cmd"] == observed[1]["cmd"]
    assert observed[0]["cwd"] == observed[1]["cwd"]
    assert observed[0]["policy_path"] == observed[1]["policy_path"]
    assert observed[0]["policy_body"] == observed[1]["policy_body"]
    assert not observed[0]["policy_path"].exists()

    first_prompt = str(observed[0]["prompt"])
    second_prompt = str(observed[1]["prompt"])
    assert "Follow strict review rules." in first_prompt
    assert "Review diff for app.py." in first_prompt
    assert second_prompt.startswith(first_prompt)
    assert len(second_prompt) > len(first_prompt)


@pytest.mark.parametrize("encoded", [False, True])
def test_valid_structured_output_after_tool_denial_skips_retry(
    initialized_orchestrator, monkeypatch, encoded
):
    app = initialized_orchestrator
    codex, ollama = _setup_review_app(app, monkeypatch)
    payload = json.dumps(APPROVED_REVIEW_DATA) if encoded else APPROVED_REVIEW_DATA
    run = Mock(
        return_value=_stream_result(
            "",
            events=[DENIED_EVENT],
            extra_fields={"structured_output": payload},
        )
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.step()

    assert run.call_count == 1
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    saved = json.loads(app.reviewer_output_json_path.read_text(encoding="utf-8"))
    assert saved["status"] == "APPROVED"
    assert saved["reviewed_by"]["attempts"] == 1
    diagnostics_dir = app.ai_dir / "diagnostics"
    assert (
        not list(diagnostics_dir.glob("agy-contract-*.json"))
        if diagnostics_dir.exists()
        else True
    )


def test_invalid_nonempty_structured_output_after_tool_denial_does_not_retry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    codex, ollama = _setup_review_app(app, monkeypatch)
    run = Mock(
        return_value=_stream_result(
            "",
            events=[DENIED_EVENT],
            extra_fields={"structured_output": "not valid json"},
        )
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.run_to_end()

    assert run.call_count == 1
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    diagnostics = list((app.ai_dir / "diagnostics").glob("agy-contract-*.json"))
    assert len(diagnostics) == 1
    assert _usage_records(app)[-1]["attempts"] == 1


@pytest.mark.parametrize(
    "first_result",
    [
        _stream_result(
            None,
            events=[DENIED_EVENT],
            extra_fields={"structured_output": "  \t\n "},
        ),
        _stream_result(
            events=[DENIED_EVENT],
            include_response=False,
        ),
    ],
)
def test_retry_succeeds_with_native_structured_output_after_whitespace_or_missing_response(
    initialized_orchestrator, monkeypatch, first_result
):
    app = initialized_orchestrator
    codex, ollama = _setup_review_app(app, monkeypatch)
    second_result = _stream_result(
        "Ignored summary prose.",
        extra_fields={"structured_output": APPROVED_REVIEW_DATA},
    )
    run = Mock(side_effect=[first_result, second_result])
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.step()

    assert run.call_count == 2
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    saved = json.loads(app.reviewer_output_json_path.read_text(encoding="utf-8"))
    assert saved["status"] == "APPROVED"
    assert saved["reviewed_by"]["attempts"] == 2
    diagnostics_dir = app.ai_dir / "diagnostics"
    assert (
        not list(diagnostics_dir.glob("agy-contract-*.json"))
        if diagnostics_dir.exists()
        else True
    )


def test_missing_response_key_without_schema_does_not_retry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "WAITING_FOR_DELIVERY"
    run = Mock(
        return_value=_stream_result(events=[DENIED_EVENT], include_response=False)
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    with pytest.raises(RuntimeError, match="unsuccessful result"):
        app.call_agy("Write report.", role="manager", model="test-model")

    assert run.call_count == 1


def test_stream_noise_and_multiple_result_events_follow_last_result(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "REVIEWING_CODE"

    noisy_empty_last = Mock(
        returncode=0,
        stdout="\n".join(
            [
                "non-json startup banner",
                json.dumps(DENIED_EVENT),
                json.dumps(
                    {
                        "event": "result",
                        "result": {"status": "SUCCESS", "response": APPROVED_REVIEW},
                    }
                ),
                "malformed {json line",
                json.dumps(
                    {"event": "result", "result": {"status": "SUCCESS", "response": ""}}
                ),
                "trailing non-json log",
            ]
        )
        + "\n",
        stderr="",
    )
    run_retry = Mock(side_effect=[noisy_empty_last, _stream_result(APPROVED_REVIEW)])
    monkeypatch.setattr(backends, "run_agy_stream", run_retry)

    reply = app.call_agy(
        "Review code.",
        role="reviewer",
        model="test-model",
        response_schema=REVIEW_SCHEMA,
    )
    assert json.loads(reply) == APPROVED_REVIEW_DATA
    assert run_retry.call_count == 2

    nonempty_last = Mock(
        returncode=0,
        stdout="\n".join(
            [
                json.dumps(DENIED_EVENT),
                json.dumps(
                    {"event": "result", "result": {"status": "SUCCESS", "response": ""}}
                ),
                json.dumps(
                    {
                        "event": "result",
                        "result": {"status": "SUCCESS", "response": APPROVED_REVIEW},
                    }
                ),
            ]
        )
        + "\n",
        stderr="",
    )
    run_no_retry = Mock(return_value=nonempty_last)
    monkeypatch.setattr(backends, "run_agy_stream", run_no_retry)

    reply = app.call_agy(
        "Review code.",
        role="reviewer",
        model="test-model",
        response_schema=REVIEW_SCHEMA,
    )
    assert json.loads(reply) == APPROVED_REVIEW_DATA
    assert run_no_retry.call_count == 1


@pytest.mark.parametrize(
    "stdout,expected_match",
    [
        (json.dumps(DENIED_EVENT) + "\n", "no result event"),
        (
            json.dumps(DENIED_EVENT)
            + "\n"
            + json.dumps({"event": "result", "result": None})
            + "\n",
            "unsuccessful result",
        ),
    ],
)
def test_missing_or_malformed_result_event_with_denial_does_not_retry(
    initialized_orchestrator, monkeypatch, stdout, expected_match
):
    app = initialized_orchestrator
    app.state["state"] = "REVIEWING_CODE"
    run = Mock(return_value=Mock(returncode=0, stdout=stdout, stderr=""))
    monkeypatch.setattr(backends, "run_agy_stream", run)

    with pytest.raises(RuntimeError, match=expected_match):
        app.call_agy(
            "Review code.",
            role="reviewer",
            model="test-model",
            response_schema=REVIEW_SCHEMA,
        )

    assert run.call_count == 1


def test_stderr_user_denied_permission_case_insensitive_triggers_retry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "PLANNING"
    run = Mock(
        side_effect=[
            _stream_result("", stderr="WARN: User Denied Permission for run_command"),
            _stream_result('{"use_sales": false}'),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    reply = app.call_agy(
        "Decide whether sales is needed.",
        role="manager",
        model="test-model",
        response_schema=SALES_SELECTION_SCHEMA,
    )

    assert json.loads(reply) == {"use_sales": False}
    assert run.call_count == 2


def test_non_reviewer_prompt_with_test_results_mentions_qa_artifacts_on_retry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "PLANNING"
    run = Mock(
        side_effect=[
            _stream_result("", events=[DENIED_EVENT]),
            _stream_result('{"use_sales": false}'),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    reply = app.call_agy(
        "Summary\nTest Results:\nExit code: 0\n10 passed\n",
        role="manager",
        model="test-model",
        response_schema=SALES_SELECTION_SCHEMA,
    )

    assert json.loads(reply) == {"use_sales": False}
    assert run.call_count == 2
    retry_prompt = json.loads(run.call_args_list[1].kwargs["input"])["message"][
        "content"
    ]
    assert "test_results.txt" in retry_prompt
    assert "json" in retry_prompt.lower()


@pytest.mark.parametrize(
    "retry_response,expect_usage_success",
    [
        ("I still cannot run commands in this sandbox.", False),
        (
            json.dumps(
                {"status": "MAYBE", "feedback": ["unsure"], "process_feedback": []}
            ),
            True,
        ),
    ],
)
def test_reviewer_pauses_without_fallback_when_retry_returns_invalid_or_schema_mismatched_json(
    initialized_orchestrator, monkeypatch, retry_response, expect_usage_success
):
    app = initialized_orchestrator
    codex, ollama = _setup_review_app(app, monkeypatch)
    run = Mock(
        side_effect=[
            _stream_result("", events=[DENIED_EVENT]),
            _stream_result(retry_response),
            _stream_result(APPROVED_REVIEW),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.run_to_end()

    assert run.call_count == 2
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "REVIEWING_CODE"
    assert app.state["pass_state"] == "REVIEWING_CODE"
    assert "Strict JSON contract failed" in app.state["human_review_details"]
    record = _usage_records(app)[-1]
    assert record["success"] is expect_usage_success
    assert record["attempts"] == 2
    diagnostics = list((app.ai_dir / "diagnostics").glob("agy-contract-*.json"))
    assert len(diagnostics) == 1
    assert diagnostics[0].stat().st_mode & 0o777 == 0o600
    policy_dir = app.ai_dir / "agy-policy"
    assert not list(policy_dir.iterdir()) if policy_dir.exists() else True


def test_retry_nonzero_exit_records_two_attempts_and_cleans_up_policy(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "REVIEWING_CODE"
    seen_policies: list[Path] = []
    outcomes = [
        _stream_result("", events=[DENIED_EVENT]),
        _stream_result("", returncode=1, stderr="cli crashed on retry"),
    ]

    def fake_stream(_cmd, **kwargs):
        seen_policies.append(Path(kwargs["env"]["MULTI_AGENTS_POLICY"]))
        return outcomes.pop(0)

    monkeypatch.setattr(backends, "run_agy_stream", fake_stream)

    with pytest.raises(RuntimeError, match="agy CLI failed with code 1"):
        app.call_agy(
            "Review code.",
            role="reviewer",
            model="test-model",
            response_schema=REVIEW_SCHEMA,
        )

    assert len(seen_policies) == 2
    assert seen_policies[0] == seen_policies[1]
    assert not seen_policies[0].exists()
    record = _usage_records(app)[-1]
    assert record["success"] is False
    assert record["attempts"] == 2


def test_unstructured_route_fallback_accumulates_retry_attempts_and_resets_between_routes(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "WAITING_FOR_DELIVERY"
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [
        ["agy", "model-a"],
        ["agy", "model-b"],
        ["codex", "model-c"],
    ]
    empty_denied = _stream_result("", events=[DENIED_EVENT])

    # Route 0 (agy/model-a) fails after 2 attempts; Route 1 (agy/model-b) succeeds on 1st attempt.
    run = Mock(
        side_effect=[empty_denied, empty_denied, _stream_result("Second AGY route ok.")]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)
    codex = Mock(return_value="Codex fallback ok.")
    monkeypatch.setattr(backends, "call_codex", codex)

    reply = app.call_role_model_routes("manager", "Write delivery summary.")

    assert reply == "Second AGY route ok."
    assert run.call_count == 3
    codex.assert_not_called()
    assert app._last_route_meta["backend"] == "agy"
    assert app._last_route_meta["route_index"] == 1
    assert app._last_route_meta["attempts"] == 3
    assert app._last_route_meta["fallback"] is True
    records = _usage_records(app)
    assert [(r["backend"], r["success"], r["attempts"]) for r in records[-2:]] == [
        ("agy", False, 2),
        ("agy", True, 1),
    ]

    # Both AGY routes fail after 2 attempts each; Route 2 (codex/model-c) succeeds.
    run_fallthrough = Mock(
        side_effect=[empty_denied, empty_denied, empty_denied, empty_denied]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run_fallthrough)

    reply = app.call_role_model_routes("manager", "Write delivery summary.")

    assert reply == "Codex fallback ok."
    assert run_fallthrough.call_count == 4
    codex.assert_called_once()
    assert app._last_route_meta["backend"] == "codex"
    assert app._last_route_meta["route_index"] == 2
    assert app._last_route_meta["attempts"] == 5
    assert app._last_route_meta["fallback"] is True
    records = _usage_records(app)
    assert [(r["backend"], r["success"], r["attempts"]) for r in records[-3:]] == [
        ("agy", False, 2),
        ("agy", False, 2),
        ("codex", True, 1),
    ]


def test_stale_agy_call_attempts_does_not_leak_into_next_call_or_mocked_call_agy(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "WAITING_FOR_DELIVERY"
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [["agy", "test-model"]]

    run = Mock(
        side_effect=[
            _stream_result("", events=[DENIED_EVENT]),
            _stream_result("Recovered report."),
            _stream_result("Clean next report."),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    assert app.call_agy("First report.", role="manager", model="test-model") == (
        "Recovered report."
    )
    assert _usage_records(app)[-1]["attempts"] == 2
    assert app._agy_call_attempts == 2

    assert app.call_agy("Second report.", role="manager", model="test-model") == (
        "Clean next report."
    )
    assert _usage_records(app)[-1]["attempts"] == 1
    assert app._agy_call_attempts == 1

    # Simulate stale attempt counter before routing through a mocked app.call_agy.
    app._agy_call_attempts = 2
    monkeypatch.setattr(app, "call_agy", Mock(return_value="Mocked AGY response."))

    reply = app.call_role_model_routes("manager", "Third report.")

    assert reply == "Mocked AGY response."
    assert app._last_route_meta["attempts"] == 1


def test_direct_configured_agy_backend_retries_once_without_ollama_fallback(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "PLANNING"
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = []
    app.config["backends"]["manager"] = "agy"
    monkeypatch.setattr(
        app, "get_active_model_for_role", Mock(return_value="test-model")
    )
    ollama = Mock()
    monkeypatch.setattr(app, "call_agent_ollama_fallback", ollama)

    run_ok = Mock(
        side_effect=[
            _stream_result("", events=[DENIED_EVENT]),
            _stream_result('{"use_sales": false}'),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run_ok)

    reply = app.call_agent(
        "manager",
        "Decide sales.",
        response_validator=is_strict_json_response,
        response_schema=SALES_SELECTION_SCHEMA,
    )
    assert json.loads(reply) == {"use_sales": False}
    assert run_ok.call_count == 2
    ollama.assert_not_called()
    assert _usage_records(app)[-1]["attempts"] == 2

    empty_denied = _stream_result("", events=[DENIED_EVENT])
    run_fail = Mock(side_effect=[empty_denied, empty_denied, empty_denied])
    monkeypatch.setattr(backends, "run_agy_stream", run_fail)

    with pytest.raises(ResponseContractError, match="Strict JSON contract failed"):
        app.call_agent(
            "manager",
            "Decide sales.",
            response_validator=is_strict_json_response,
            response_schema=SALES_SELECTION_SCHEMA,
        )

    assert run_fail.call_count == 2
    ollama.assert_not_called()
    assert _usage_records(app)[-1]["attempts"] == 2


def test_owner_continue_after_exhausted_retry_recovers_on_subsequent_retry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    codex, ollama = _setup_review_app(app, monkeypatch)
    empty_denied = _stream_result("", events=[DENIED_EVENT])
    run = Mock(
        side_effect=[
            empty_denied,
            empty_denied,
            empty_denied,
            _stream_result(APPROVED_REVIEW),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    app.run_to_end()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["resume_state"] == "REVIEWING_CODE"
    assert run.call_count == 2

    assert owner_actions.apply_continue(app) is True
    assert app.state["state"] == "REVIEWING_CODE"

    app.step()

    assert run.call_count == 4
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    saved = json.loads(app.reviewer_output_json_path.read_text(encoding="utf-8"))
    assert saved["status"] == "APPROVED"
    assert saved["reviewed_by"]["attempts"] == 2
    assert saved["reviewed_by"]["fallback"] is False


def test_cancellation_before_retry_records_single_cancelled_attempt(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "REVIEWING_CODE"

    def cancel_during_first(_cmd, **_kwargs):
        app.request_pause(cancel_model=True)
        return _stream_result("", events=[DENIED_EVENT])

    run = Mock(side_effect=cancel_during_first)
    monkeypatch.setattr(backends, "run_agy_stream", run)

    with pytest.raises(ModelCallCancelled):
        app.call_agy(
            "Review code.",
            role="reviewer",
            model="test-model",
            response_schema=REVIEW_SCHEMA,
        )

    assert run.call_count == 1
    record = _usage_records(app)[-1]
    assert record["success"] is False
    assert record["error_category"] == "cancelled"
    assert record["attempts"] == 1


def test_empty_structured_output_with_nonempty_response_does_not_retry(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "REVIEWING_CODE"
    run = Mock(
        return_value=_stream_result(
            APPROVED_REVIEW,
            events=[DENIED_EVENT],
            extra_fields={"structured_output": ""},
        )
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    with pytest.raises(ResponseContractError):
        app.call_agy(
            "Review code.",
            role="reviewer",
            model="test-model",
            response_schema=REVIEW_SCHEMA,
        )

    assert run.call_count == 1


def test_unstructured_plan_call_ignores_structured_output_and_retries_empty_response(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.state["state"] = "WAITING_FOR_DELIVERY"
    run = Mock(
        side_effect=[
            _stream_result(
                "",
                events=[DENIED_EVENT],
                extra_fields={"structured_output": {"unrelated": True}},
            ),
            _stream_result("Final delivery summary."),
        ]
    )
    monkeypatch.setattr(backends, "run_agy_stream", run)

    reply = app.call_agy("Write final summary.", role="manager", model="test-model")

    assert reply == "Final delivery summary."
    assert run.call_count == 2
