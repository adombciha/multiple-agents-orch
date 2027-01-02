"""Edge, error, and caller-level tests for QA verdict source lines (#199)."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, model_router, vendor_quota
from orchestrator.core.status import owner_review_kind
from orchestrator.roles.qa_report import render_qa_reports
from tests.roles.test_qa_json_contract import configure_routes, result

UNGROUNDED_FAILURE = (
    "QA_STATUS: FAILED\nFiles exist so initial approval must have been violated."
)


def _two_senior_workers(app, monkeypatch):
    app.state["tasks"].append(
        {
            "id": "T2",
            "status": "completed",
            "target_files": ["app.py"],
            "rd_level": "senior",
            "qa_level": "senior",
        }
    )
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(
            return_value=(
                [("qa-1", "senior"), ("qa-2", "senior")],
                {"T1": "qa-1", "T2": "qa-2"},
            )
        ),
    )


def _sections(report: str) -> dict[str, str]:
    out = {}
    for block in report.split("\n\n"):
        header = block.splitlines()[0]
        out[header] = block
    return out


def test_same_level_qa_workers_keep_separate_sources(qa_app, monkeypatch):
    app = qa_app
    _two_senior_workers(app, monkeypatch)
    configure_routes(app, monkeypatch, [result()])
    app.config["role_model_routes"]["qa_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]

    codex_calls = 0

    def codex(orchestrator, *args, **kwargs):
        nonlocal codex_calls
        codex_calls += 1
        if codex_calls == 1:
            orchestrator._resolved_cloud_model = "gpt-5"
            return result()
        raise RuntimeError("codex crashed")

    monkeypatch.setattr(backends, "call_codex", codex)
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    app.step_testing()

    assert app.state["state"] == "REVIEWING_CODE"
    sections = _sections(app.qa_report_path.read_text(encoding="utf-8"))
    assert sections["## qa-1 (senior)"].startswith(
        "## qa-1 (senior)\nQA_STATUS: PASSED"
    )
    assert sections["## qa-1 (senior)"].endswith(
        "\nAnswered by: codex/gpt-5 (configured route: codex/auto)"
    )
    assert sections["## qa-2 (senior)"].startswith(
        "## qa-2 (senior)\nQA_STATUS: PASSED"
    )
    assert sections["## qa-2 (senior)"].endswith(
        "\nAnswered by: ollama/first:v1 (configured route: codex/auto)"
    )
    messages = [str(call.args[0]) for call in warning.call_args_list]
    verdict_warnings = [m for m in messages if "verdict came from" in m]
    assert len(verdict_warnings) == 1
    assert "qa_senior" in verdict_warnings[0]
    assert "ollama/first:v1" in verdict_warnings[0]
    assert "codex/auto" in verdict_warnings[0]


def test_same_level_worker_exhaustion_keeps_other_workers_source(qa_app, monkeypatch):
    app = qa_app
    _two_senior_workers(app, monkeypatch)
    configure_routes(app, monkeypatch, [result(), "{}", "{}", "{}"])
    app.config["role_model_routes"]["qa_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    monkeypatch.setattr(
        backends, "call_codex", Mock(side_effect=RuntimeError("codex crashed"))
    )

    app.step_testing()

    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert app.state["human_review_source"] == "QA_RESPONSE"
    sections = _sections(app.qa_report_path.read_text(encoding="utf-8"))
    assert sections["## qa-1 (senior)"].endswith(
        "\nAnswered by: ollama/first:v1 (configured route: codex/auto)"
    )
    assert "QA routes exhausted" in sections["## qa-2 (senior)"]
    assert "Answered by" not in sections["## qa-2 (senior)"]


def test_exhausted_correction_clears_the_first_calls_source(qa_app, monkeypatch):
    app = qa_app
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["qa_senior"] = [["codex", "auto"]]
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    calls = 0

    def fake_codex(orchestrator, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            orchestrator._resolved_cloud_model = "gpt-5"
            return result(
                status="FAILED",
                summary="Files exist so initial approval must have been violated.",
            )
        raise RuntimeError("all QA routes failed")

    monkeypatch.setattr(backends, "call_codex", fake_codex)

    app.step_testing()

    assert calls == 2
    assert "qa-1" not in app.qa.qa_sources
    report = app.qa_report_path.read_text(encoding="utf-8")
    assert "QA routes exhausted" in report
    assert "Answered by" not in report
    assert "gpt-5" not in report
    assert app.state["human_review_source"] == "QA_RESPONSE"


def test_ollama_router_reorder_within_same_backend_logs_no_warning(qa_app, monkeypatch):
    app = qa_app
    configure_routes(app, monkeypatch, [result()])
    app.config["ollama_router_enabled"] = True
    monkeypatch.setattr(
        model_router,
        "route_ollama_model_with_router",
        Mock(
            side_effect=lambda _orch, _role, candidates, *_a, **_kw: list(
                reversed(candidates)
            )
        ),
    )
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    app.step_testing()

    assert app.state["state"] == "REVIEWING_CODE"
    report = app.qa_report_path.read_text(encoding="utf-8")
    assert "Answered by: ollama/third:v1 (configured route: ollama/auto)" in report
    assert not any(
        "verdict came from" in str(call.args[0]) for call in warning.call_args_list
    )


def test_qa_local_only_still_forces_ollama_and_records_ollama_source(
    qa_app, monkeypatch
):
    app = qa_app
    configure_routes(app, monkeypatch, [result()])
    app.config["qa_local_only"] = True
    app.config["role_model_routes"]["qa_senior"] = [
        ["codex", "auto"],
        ["agy", "agy-x"],
    ]
    codex = Mock(side_effect=AssertionError("Unexpected codex call"))
    agy = Mock(side_effect=AssertionError("Unexpected agy call"))
    monkeypatch.setattr(backends, "call_codex", codex)
    monkeypatch.setattr(backends, "call_agy", agy)

    app.step_testing()

    codex.assert_not_called()
    agy.assert_not_called()
    assert app.state["state"] == "REVIEWING_CODE"
    report = app.qa_report_path.read_text(encoding="utf-8")
    assert "Answered by: ollama/first:v1" in report


def test_failed_qa_section_keeps_status_header_and_legacy_revise_kind(
    qa_app, monkeypatch
):
    app = qa_app
    monkeypatch.setattr(app, "run_command", Mock(return_value=(1, "AssertionError")))
    failed = result(
        status="FAILED",
        summary="Tests failed.",
        findings=[
            {
                "kind": "code",
                "file": "app.py",
                "requirement": "Only modify app.py.",
                "evidence": "AssertionError",
                "fix": "Fix app.py",
            }
        ],
    )
    configure_routes(app, monkeypatch, [failed])
    app.config["role_model_routes"]["qa_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    monkeypatch.setattr(
        backends, "call_codex", Mock(side_effect=RuntimeError("codex crashed"))
    )

    app.step_testing()

    report = app.qa_report_path.read_text(encoding="utf-8")
    assert report.startswith("## qa-1 (senior)\nQA_STATUS: FAILED\n")
    assert report.endswith(
        "\nAnswered by: ollama/first:v1 (configured route: codex/auto)"
    )
    legacy_pause = {
        "state": "WAITING_FOR_OWNER",
        "human_review_source": "QA",
        "resume_state": "IMPLEMENTING",
        "pass_state": "REVIEWING_CODE",
        "human_review_details": report,
    }
    assert owner_review_kind(legacy_pause) == "revise"


@pytest.mark.parametrize("model", [None, ""])
def test_render_qa_reports_omits_slash_when_model_is_falsy(model):
    rendered = render_qa_reports(
        [("qa-1", "senior", "QA_STATUS: PASSED\nOK")],
        {"qa-1": {"backend": "ollama", "model": model, "configured_route": "ollama"}},
    )
    assert rendered == (
        "## qa-1 (senior)\nQA_STATUS: PASSED\nOK\n"
        "Answered by: ollama (configured route: ollama)"
    )


def test_delivery_source_ignores_missing_or_other_role_and_falls_back_to_backend(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app._last_delivery = None
    assert app.delivery_source("qa_senior") == {}

    app._last_delivery = ("reviewer", "codex", "gpt-5")
    assert app.delivery_source("qa_senior") == {}

    app.config["role_model_routes"].pop("qa_senior", None)
    app.config.setdefault("backends", {})["qa_senior"] = "codex"
    app._last_delivery = ("qa_senior", "ollama", "gemma:v1")
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    assert app.delivery_source("qa_senior") == {
        "backend": "ollama",
        "model": "gemma:v1",
        "configured_route": "codex",
        "route_index": 0,
        "attempts": 1,
        "fallback": True,
    }
    warning.assert_called_once()
    msg = str(warning.call_args.args[0])
    assert "qa_senior" in msg and "ollama/gemma:v1" in msg and "codex" in msg


def test_stale_qa_source_from_previous_round_is_cleared_on_retry(qa_app, monkeypatch):
    app = qa_app
    configure_routes(app, monkeypatch, [result()])
    app.step_testing()
    assert "Answered by: ollama/first:v1" in app.qa_report_path.read_text(
        encoding="utf-8"
    )
    assert "qa-1" in app.qa.qa_sources

    app.state["state"] = "TESTING"
    monkeypatch.setattr(app, "call_agent", Mock(return_value=result()))
    app.step_testing()

    assert "qa-1" not in app.qa.qa_sources
    assert "Answered by" not in app.qa_report_path.read_text(encoding="utf-8")


def test_non_senior_qa_worker_checks_matching_role(qa_app, monkeypatch):
    app = qa_app
    app.state["tasks"][0]["qa_level"] = "middle"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("qa-1", "middle")], {"T1": "qa-1"})),
    )
    configure_routes(app, monkeypatch, [result()])
    app.config["role_model_routes"]["qa_middle"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    app.config["role_model_routes"]["qa_senior"] = [["agy", "agy-x"]]
    monkeypatch.setattr(
        backends, "call_codex", Mock(side_effect=RuntimeError("codex crashed"))
    )
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    app.step_testing()

    report = app.qa_report_path.read_text(encoding="utf-8")
    assert report.startswith("## qa-1 (middle)\nQA_STATUS: PASSED")
    assert report.endswith(
        "\nAnswered by: ollama/first:v1 (configured route: codex/auto)"
    )
    assert any(
        "qa_middle" in str(call.args[0]) and "codex/auto" in str(call.args[0])
        for call in warning.call_args_list
    )
