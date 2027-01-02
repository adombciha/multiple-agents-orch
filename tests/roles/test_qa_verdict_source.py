from unittest.mock import Mock

from tests.roles.test_qa_json_contract import configure_routes, result


def test_qa_report_names_the_fallback_that_answered(qa_app, monkeypatch):
    app = qa_app
    configure_routes(app, monkeypatch, [result()])
    app.config["role_model_routes"]["qa_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_codex",
        Mock(side_effect=RuntimeError("codex crashed")),
    )
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    app.step_testing()
    report = app.qa_report_path.read_text()
    assert "Answered by: ollama/first:v1 (configured route: codex/auto)" in report
    assert report.startswith("## qa-1 (senior)\nQA_STATUS: PASSED")
    messages = [str(call.args[0]) for call in warning.call_args_list]
    assert any(
        "qa_senior" in m and "ollama/first:v1" in m and "codex/auto" in m
        for m in messages
    )
    assert app.state["state"] == "REVIEWING_CODE"


def test_qa_report_names_the_model_whose_reply_was_kept(qa_app, monkeypatch):
    app = qa_app
    configure_routes(app, monkeypatch, ["not JSON", "{}", result()])
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    app.step_testing()
    report = app.qa_report_path.read_text()
    assert "Answered by: ollama/second:v1 (configured route: ollama/auto)" in report
    assert not any(
        "first:v1" in line for line in report.splitlines() if "Answered by" in line
    )
    assert not any(
        "verdict came from" in str(call.args[0]) for call in warning.call_args_list
    )


def test_exhausted_qa_worker_has_no_source_line(qa_app, monkeypatch):
    app = qa_app
    configure_routes(app, monkeypatch, ["{}"] * 4)
    app.step_testing()
    report = app.qa_report_path.read_text()
    assert "QA routes exhausted" in report
    assert "Answered by" not in report


def test_mocked_call_without_a_recorded_delivery_adds_no_source_line(
    qa_app, monkeypatch
):
    app = qa_app
    app._last_delivery = ("qa_senior", "agy", "stale-model")
    monkeypatch.setattr(app, "call_agent", Mock(return_value=result()))
    app.step_testing()
    assert app.qa_report_path.read_text() == (
        "## qa-1 (senior)\nQA_STATUS: PASSED\nAll requested offline tests passed."
        "\nQA_FINDINGS: []"
    )
