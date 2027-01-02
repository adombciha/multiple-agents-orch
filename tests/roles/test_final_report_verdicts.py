"""The final report carries each recorded verdict and who gave it (#199)."""

from __future__ import annotations

from orchestrator.delivery import verification
from tests.delivery.test_delivery_test_run import RECORDED, _app, _model
from tests.roles.test_review_verdict_source import APPROVED, _backends, _review_app

HEADING = "## Verdicts (recorded by the orchestrator)"
TEST_RUN_HEADING = "## Test Run (recorded by the orchestrator)"


def test_final_report_names_the_reviewer_fallback(tmp_path, monkeypatch):
    app = _review_app(tmp_path, monkeypatch)
    _backends(monkeypatch, APPROVED)

    app.step_reviewing_code()

    prompts = []

    def fake_call_manager(prompt, *args, **kwargs):
        prompts.append(prompt)
        return "## Outcome\nReviewed by the cloud model."

    monkeypatch.setattr(app.manager, "call_manager", fake_call_manager)

    summary, _ = app.manager._write_summary("r", "q", "stat", "qa", "rev")

    expected = (
        "- Reviewer: APPROVED, answered by agy/agy-x "
        "(configured route: codex/auto), not the configured backend"
    )
    assert expected in summary
    assert expected in prompts[0]
    assert "- Architect: no verdict recorded" in summary
    assert summary.count(HEADING) == 1
    assert summary.index(TEST_RUN_HEADING) < summary.index(HEADING)


def test_delivery_report_lists_qa_and_unrecorded_sources(tmp_path, no_git, monkeypatch):
    app = _app(
        tmp_path,
        test_run=RECORDED,
        qa_verdicts=[
            {
                "worker": "qa-1",
                "level": "senior",
                "status": "PASSED",
                "backend": "ollama",
                "model": "first:v1",
                "configured_route": "codex/auto",
            },
            {"worker": "qa-2", "level": "junior", "status": None},
        ],
    )
    _model(app, monkeypatch, {"text": "## Outcome\nDelivered."})

    app.run_to_end()

    report = app.final_report_path.read_text(encoding="utf-8")
    assert (
        "- QA qa-1 (senior): PASSED, answered by ollama/first:v1 "
        "(configured route: codex/auto), not the configured backend"
    ) in report
    assert (
        "- QA qa-2 (junior): no valid verdict, answering backend not recorded" in report
    )
    assert "- Reviewer: APPROVED, answering backend not recorded" in report
    assert report.count(HEADING) == 1
    assert app.state["delivery"]["delivered"] is True


def test_step_completed_report_lists_verdicts(tmp_path, no_git, monkeypatch):
    app = _app(
        tmp_path,
        state="COMPLETED",
        delivery={"delivered": False, "report_done": False},
        review_verdicts={
            "architect": {
                "status": "APPROVED",
                "backend": "codex",
                "model": "gpt-x",
                "configured_route": "codex/auto",
            }
        },
    )
    _model(app, monkeypatch, {"text": "## Outcome\nDone."})

    app.step_completed()

    report = app.final_report_path.read_text(encoding="utf-8")
    expected = (
        "- Architect: APPROVED, answered by codex/gpt-x (configured route: codex/auto)"
    )
    matching = [line for line in report.splitlines() if expected in line]
    assert len(matching) == 1
    assert "not the configured backend" not in matching[0]
    assert "- QA: no QA round was recorded" in report


def test_render_verdicts_without_records(tmp_path, no_git):
    app = _app(tmp_path)

    rendered = verification.render_verdicts(app)

    assert HEADING in rendered
    assert "- Architect: no verdict recorded" in rendered
    assert "- Reviewer: no verdict recorded" in rendered
    assert "- QA: no QA round was recorded" in rendered


def test_render_verdicts_handles_route_without_slash_and_slashed_model(
    tmp_path, no_git
):
    app = _app(
        tmp_path,
        review_verdicts={
            "architect": {
                "status": "APPROVED",
                "backend": "codex",
                "model": "gpt-x",
                "configured_route": "codex",
            },
            "reviewer": "legacy-string",
        },
        qa_verdicts=[
            {
                "worker": "qa-1",
                "level": "senior",
                "status": "PASSED",
                "backend": "ollama",
                "model": "org/model:v1",
                "configured_route": "ollama/org/model:v1",
            },
            "bad-entry",
        ],
    )

    rendered = verification.render_verdicts(app)

    arch_line = (
        "- Architect: APPROVED, answered by codex/gpt-x (configured route: codex)"
    )
    assert arch_line in rendered
    assert "not the configured backend" not in rendered
    assert "- Reviewer: no verdict recorded" in rendered
    assert (
        "- QA qa-1 (senior): PASSED, answered by ollama/org/model:v1 "
        "(configured route: ollama/org/model:v1)"
    ) in rendered


def test_manager_prompt_carries_the_verdict_block(tmp_path, no_git, monkeypatch):
    app = _app(
        tmp_path,
        test_run=RECORDED,
        review_verdicts={"architect": {"status": "CHANGES_REQUESTED"}},
    )
    prompts = _model(app, monkeypatch, {"text": "## Outcome\nDelivered."})

    app.run_to_end()

    assert HEADING in prompts[0]
    assert (
        "- Architect: CHANGES_REQUESTED, answering backend not recorded" in prompts[0]
    )


def test_render_verdicts_ignores_malformed_state(tmp_path, no_git):
    app = _app(tmp_path, review_verdicts=["x"], qa_verdicts="oops")

    rendered = verification.render_verdicts(app)

    assert "- Architect: no verdict recorded" in rendered
    assert "- QA: no QA round was recorded" in rendered


def test_render_verdicts_flags_backend_differing_from_route(tmp_path, no_git):
    app = _app(
        tmp_path,
        qa_verdicts=[
            {
                "worker": "qa-1",
                "level": "senior",
                "status": "FAILED",
                "backend": "agy",
                "model": "org/m",
                "configured_route": "ollama/org/m",
            }
        ],
    )

    rendered = verification.render_verdicts(app)

    assert (
        "- QA qa-1 (senior): FAILED, answered by agy/org/m "
        "(configured route: ollama/org/m), not the configured backend"
    ) in rendered
