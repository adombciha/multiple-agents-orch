"""Offline regression tests for role memory audit issues #68 and #69."""

from __future__ import annotations

import json
import time
from unittest.mock import Mock

from orchestrator.core import junit_report
from orchestrator.memory import brain, memory_inject, memory_retro, role_memory


def _seed_memory(
    app,
    *,
    family: str = "developer",
    kind: str = "expertise",
    status: str = "trial",
    content: str,
    trigger_kind: str | None = None,
    trigger_key: str | None = None,
    trigger_files: tuple[str, ...] = (),
    created_at: float | None = None,
) -> int:
    now = time.time() if created_at is None else created_at
    mid = brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, trigger_kind,"
        " trigger_key, trigger_files, source, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,'retro',?,?)",
        (
            family,
            kind,
            content,
            status,
            trigger_kind,
            trigger_key,
            json.dumps(list(trigger_files)),
            now,
            now,
        ),
    )
    memory_inject.sync_fts(app)
    return mid


def _counts(app, mid: int) -> tuple[str, int, int, int]:
    return brain.read(
        app,
        "SELECT status, injected_attempts, helped, not_helped FROM role_memories WHERE id = ?",
        (mid,),
    )[0]


def test_expertise_rejected_and_failed_attempts_score_not_helped(
    initialized_orchestrator,
):
    app = initialized_orchestrator
    app.config["role_memory_baseline_override"] = True
    app.state.update(
        run_id="run-68",
        run_attempt=1,
        tasks=[
            {
                "id": "T1",
                "description": "Refactor parser module validation",
                "target_files": ["src/parser.py"],
                "status": "pending",
            }
        ],
        active_task_id="T1",
    )
    mid = _seed_memory(app, content="Keep parser module validation deterministic.")

    # Attempt 1: owner rejects without extra events -> not_helped.
    prompt = memory_inject.system_prompt_for(app, "developer_junior", "SYS") or ""
    assert "Keep parser module validation deterministic." in prompt
    role_memory.record_outcome(app, app.state, "reject")
    assert _counts(app, mid)[2:] == (0, 1)

    # Attempt 2: workflow reaches FAILED -> not_helped -> retired by evidence.
    app.state["run_attempt"] = 2
    app.state["state"] = "FAILED"
    assert "Keep parser module validation deterministic." in (
        memory_inject.system_prompt_for(app, "developer_junior", "SYS") or ""
    )
    role_memory.record_outcome(app, app.state, "start")
    status, injected, helped, not_helped = _counts(app, mid)
    assert (status, injected, helped, not_helped) == ("retired", 2, 0, 2)


def test_test_lesson_not_helped_by_junit_ok_alone_requires_node_passed(
    qa_app, monkeypatch
):
    qa_app.config["role_memory_baseline_override"] = True
    qa_app.state.update(
        run_id="run-68-junit",
        run_attempt=1,
        tasks=[
            {
                "id": "T1",
                "description": "Fix alpha",
                "target_files": ["app.py"],
                "status": "completed",
                "rd_level": "senior",
                "qa_level": "senior",
            }
        ],
        active_task_id="T1",
    )
    key = "tests/test_alpha.py::test_target"
    mid = _seed_memory(
        qa_app,
        kind="lesson",
        content="Check test_target after touching app.py.",
        trigger_kind="test",
        trigger_key=key,
        trigger_files=("app.py",),
    )

    # Only junit_status=ok (another test ran, target did NOT pass) -> not helped.
    assert "Check test_target" in (
        memory_inject.system_prompt_for(qa_app, "developer_senior", "SYS") or ""
    )
    role_memory.record_event(qa_app, "developer", "junit_status", detail="ok")
    role_memory.record_outcome(qa_app, qa_app.state, "reset")
    assert _counts(qa_app, mid)[1:] == (1, 0, 0)

    # Next attempt: QA parses JUnit XML where target node actually passed -> helped.
    qa_app.state["run_attempt"] = 2
    assert "Check test_target" in (
        memory_inject.system_prompt_for(qa_app, "developer_senior", "SYS") or ""
    )
    xml_ok = (
        "<testsuites><testsuite>"
        '<testcase classname="tests.test_alpha" name="test_target" file="tests/test_alpha.py"/>'
        '<testcase classname="tests.test_alpha" name="test_other" file="tests/test_alpha.py"/>'
        "</testsuite></testsuites>"
    )
    xml_path = junit_report.xml_path(qa_app)
    xml_path.write_text(xml_ok, encoding="utf-8")
    from orchestrator.roles import qa as qa_module

    qa_module._record_junit_events(qa_app, "2 passed", xml_path)
    role_memory.record_outcome(qa_app, qa_app.state, "reset")
    assert _counts(qa_app, mid)[1:] == (2, 1, 0)


def test_expertise_retrieval_ignores_stopwords_and_requires_two_hits(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_memory_baseline_override"] = True
    app.state.update(run_id="run-68-fts", run_attempt=1)
    _seed_memory(
        app,
        status="active",
        content="The parser and that database migration should stay small.",
    )

    # Only stopwords in query -> nothing injected (both FTS and LIKE fallback).
    app.state["tasks"] = [
        {
            "id": "T1",
            "description": "The and that with from should this",
            "target_files": [],
            "status": "pending",
        }
    ]
    app.state["active_task_id"] = "T1"
    assert "database migration" not in (
        memory_inject.system_prompt_for(app, "developer_junior", "SYS") or ""
    )

    # Only 1 non-stopword hit ("parser") -> not injected.
    app.state["tasks"][0]["description"] = "Inspect parser output"
    assert "database migration" not in (
        memory_inject.system_prompt_for(app, "developer_junior", "SYS") or ""
    )

    # 2 non-stopword hits ("database", "migration") -> injected.
    app.state["tasks"][0]["description"] = "Update database migration script"
    assert "database migration" in (
        memory_inject.system_prompt_for(app, "developer_junior", "SYS") or ""
    )

    monkeypatch.setattr(brain, "trigram_available", lambda _orch: False)
    app.state["tasks"][0]["description"] = "The and that with from should this"
    assert "database migration" not in (
        memory_inject.system_prompt_for(app, "developer_junior", "SYS") or ""
    )
    app.state["tasks"][0]["description"] = "Update database migration script"
    assert "database migration" in (
        memory_inject.system_prompt_for(app, "developer_junior", "SYS") or ""
    )


def test_retro_guard_rejects_overlap_with_event_type_words_only():
    trigger = "test failed tests/test_billing.py::test_invoice"
    generic = [
        {"kind": "expertise", "content": "Always check the failed test carefully."}
    ]
    assert memory_retro.guard("developer", generic, trigger, [], "") == []

    specific = [
        {"kind": "expertise", "content": "Verify test_invoice rounding in billing."}
    ]
    kept = memory_retro.guard("developer", specific, trigger, [], "")
    assert len(kept) == 1


def test_plan_rejected_records_architect_reason_and_manager_retro_needs_approval(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["role_memory_baseline_override"] = True
    app.state.update(
        run_id="run-69",
        run_attempt=1,
        state="REVIEWING_PLAN",
        last_developer_role="developer_junior",
    )
    app.requirements_path.write_text("Add cache invalidation.", encoding="utf-8")
    app.plan_path.write_text("Update cache.py.", encoding="utf-8")
    monkeypatch.setattr(app, "consult_specialists", Mock(return_value=""))
    verdict = json.dumps(
        {
            "status": "REJECTED",
            "feedback": ["Missing cache invalidation rollback path"],
        }
    )
    monkeypatch.setattr(app, "call_agent", Mock(return_value=verdict))

    app.step_reviewing_plan()

    events = brain.read(
        app, "SELECT family, event_type, detail FROM memory_events ORDER BY seq"
    )
    assert len(events) == 1
    assert events[0][0:2] == ("manager", "plan_rejected")
    assert "Missing cache invalidation rollback path" in events[0][2]
    assert "PLAN_STATUS" not in events[0][2]

    # Queue + drain manager retrospective -> must enter pending_approval.
    role_memory.record_outcome(app, app.state, "reject")
    monkeypatch.setattr(
        app,
        "call_role_model_routes",
        Mock(
            return_value=json.dumps(
                {
                    "memories": [
                        {
                            "kind": "expertise",
                            "content": "Include a rollback path for cache invalidation.",
                        }
                    ]
                }
            )
        ),
    )
    memory_retro.drain(app)

    rows = brain.read(
        app, "SELECT family, kind, status, content FROM role_memories ORDER BY id"
    )
    assert rows == [
        (
            "manager",
            "expertise",
            "pending_approval",
            "Include a rollback path for cache invalidation.",
        )
    ]
