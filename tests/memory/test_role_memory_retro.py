"""Role memory step 10: gated retrospectives write trial lessons and expertise."""

import json
import sys
import time
from unittest.mock import Mock, patch

import pytest

from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.cli import main as orchestrator_main
from orchestrator.core.config import DEFAULT_CONFIG
from orchestrator.core.errors import ModelCallCancelled
from orchestrator.memory import (
    brain,
    memory_inject,
    memory_report,
    memory_retro,
    role_memory,
)

RUN = "run-1"
KEY = "tests/test_a.py::test_x"
FILES = ("tests/test_a.py",)
JUNIT_OK = ("developer", "junit_status", "", "ok", ())
LESSON = json.dumps(
    {"memories": [{"kind": "lesson", "content": "Run test_a after editing app.py."}]}
)


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        initialized_orchestrator, "cleanup_worktree", Mock(return_value=True)
    )
    initialized_orchestrator.state.update(run_id=RUN, run_attempt=1)
    initialized_orchestrator.config["role_memory_baseline_override"] = True
    monkeypatch.setattr(
        initialized_orchestrator,
        "call_role_model_routes",
        Mock(return_value=LESSON),
    )
    return initialized_orchestrator


def close_attempt(app, *events, **state):
    """Record events for the current attempt, close it with a reject, bump the attempt."""
    for family, event_type, key, detail, files in events:
        role_memory.record_event(
            app, family, event_type, key=key, detail=detail, files=files
        )
    app.state.update(state)
    role_memory.record_outcome(app, app.state, "reject")
    app.state["run_attempt"] = int(app.state["run_attempt"]) + 1


def failed(key=KEY):
    return ("developer", "test_failed", key, "", FILES)


def queue(app):
    return brain.read(
        app,
        "SELECT id, family, trigger_key, failed_tries FROM pending_retrospectives"
        " ORDER BY id",
    )


def repeat_failure(app):
    close_attempt(app, failed(), JUNIT_OK)
    close_attempt(app, JUNIT_OK)
    close_attempt(app, failed(), JUNIT_OK)


def planning(app):
    app.state["state"] = "PLANNING"
    app.save_state()


def insert_item(app, family, key="", created=0, seqs=()):
    return brain.write(
        app,
        "INSERT INTO pending_retrospectives (ai_dir, run_id, attempt, family,"
        " trigger_key, event_seqs, failed_tries, created_family_attempt)"
        " VALUES (?,?,?,?,?,?,0,?)",
        (str(app.ai_dir), RUN, 1, family, key, json.dumps(list(seqs)), created),
    )


def test_repeated_test_failure_queues_retro_and_drain_writes_trial_lesson(app):
    repeat_failure(app)
    assert [row[1:3] for row in queue(app)] == [("developer", KEY)]
    planning(app)

    memory_retro.drain_if_due(app)

    app.call_role_model_routes.assert_called_once()
    assert app.call_role_model_routes.call_args[0][0] == "memory_retro_developer"
    rows = brain.read(
        app,
        "SELECT kind, status, trigger_kind, trigger_key, trigger_files, source"
        " FROM role_memories",
    )
    assert rows == [("lesson", "trial", "test", KEY, '["tests/test_a.py"]', "retro")]
    assert queue(app) == []


def test_chronic_failure_is_not_queued(app):
    # The second failure is still "repeated", so learning starts at the third.
    app.config["role_memory_baseline_override"] = False
    for _ in range(2):
        close_attempt(app, failed(), JUNIT_OK)
    app.config["role_memory_baseline_override"] = True
    close_attempt(app, failed(), JUNIT_OK)

    assert queue(app) == []


def test_two_consecutive_failures_queue_a_developer_retro(app):
    for _ in range(2):
        close_attempt(app, failed(), JUNIT_OK)

    assert [row[1:3] for row in queue(app)] == [("developer", KEY)]


def test_two_failures_around_a_skipped_attempt_queue_a_developer_retro(app):
    close_attempt(app, failed(), JUNIT_OK)
    close_attempt(app)  # tests did not run
    close_attempt(app, failed(), JUNIT_OK)

    assert [row[1:3] for row in queue(app)] == [("developer", KEY)]


def test_no_queue_before_baseline(app):
    app.config["role_memory_baseline_override"] = False
    repeat_failure(app)

    assert queue(app) == []


def test_repeated_record_outcome_queues_once(app):
    close_attempt(app, failed(), JUNIT_OK)
    close_attempt(app, JUNIT_OK)
    role_memory.record_event(app, "developer", "test_failed", key=KEY, files=FILES)
    role_memory.record_event(app, "developer", "junit_status", detail="ok")
    role_memory.record_outcome(app, app.state, "reject")
    role_memory.record_outcome(app, app.state, "reset")

    assert len(queue(app)) == 1


def test_key_with_existing_memory_is_not_queued(app):
    brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, trigger_key,"
        " source, created_at, updated_at) VALUES ('developer', 'lesson', 'x',"
        " 'retired', ?, 'retro', 0, 0)",
        (KEY,),
    )
    repeat_failure(app)

    assert queue(app) == []


def test_drain_runs_once_per_attempt(app):
    repeat_failure(app)
    planning(app)
    app.call_role_model_routes.side_effect = RuntimeError("boom")

    memory_retro.drain_if_due(app)
    memory_retro.drain_if_due(app)

    assert app.call_role_model_routes.call_count == 1
    assert queue(app)[0][3] == 1


def test_run_to_end_drains_the_queue(app):
    repeat_failure(app)
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["role_memory_baseline_override"] = True
    app.config_path.write_text(json.dumps(config), encoding="utf-8")
    planning(app)

    def step():
        app.state["state"] = "FAILED"
        app.save_state()

    with patch.object(app, "step", side_effect=step):
        app.run_to_end()

    app.call_role_model_routes.assert_called_once()
    assert queue(app) == []


def test_unavailable_backend_is_not_called_or_counted(app):
    repeat_failure(app)
    app.state["quota_exhausted_backends"] = {"codex": time.time() + 3600}

    memory_retro.drain(app)

    app.call_role_model_routes.assert_not_called()
    assert queue(app)[0][3] == 0


def test_failed_retro_dropped_after_three_tries_and_reported(app):
    repeat_failure(app)
    app.call_role_model_routes.side_effect = RuntimeError("boom")

    for _ in range(3):
        memory_retro.drain(app)

    assert queue(app) == []
    dropped = memory_report.render(app).split("Dropped:")[1]
    assert f"- developer {KEY}: failed 3 times: RuntimeError: boom" in dropped


def test_failed_retro_does_not_mark_workflow_route_failed(app, monkeypatch):
    repeat_failure(app)
    monkeypatch.delattr(app, "call_role_model_routes")
    app.config.update(role_memory_baseline_override=True, ollama_router_enabled=False)

    with patch.object(app, "call_codex", side_effect=RuntimeError("boom")) as codex:
        memory_retro.drain(app)

    codex.assert_called_once()
    assert "codex/auto" not in app.state["failed_model_routes"]
    assert queue(app)[0][3] == 1


def test_cancelled_retro_stops_drain_without_counting(app):
    repeat_failure(app)
    insert_item(app, "manager")
    app.state["failed_model_routes"] = ["agy/x"]
    app.call_role_model_routes.side_effect = ModelCallCancelled("cancel")

    memory_retro.drain(app)

    app.call_role_model_routes.assert_called_once()
    assert [row[3] for row in queue(app)] == [0, 0]
    assert app.state["failed_model_routes"] == ["agy/x"]


def test_at_most_two_calls_per_drain(app):
    for family in ("qa", "manager", "developer"):
        insert_item(app, family)
    app.call_role_model_routes.return_value = '{"memories": []}'

    memory_retro.drain(app)

    roles = [c[0][0] for c in app.call_role_model_routes.call_args_list]
    assert roles == ["memory_retro_developer", "memory_retro_manager"]
    assert [row[1] for row in queue(app)] == ["qa"]


def test_expired_item_is_dropped_without_call(app):
    insert_item(app, "manager", created=-memory_retro.QUEUE_EXPIRY_ATTEMPTS)

    memory_retro.drain(app)

    app.call_role_model_routes.assert_not_called()
    assert queue(app) == []
    assert "- manager -: expired" in memory_report.render(app)


def test_role_memory_disabled_skips_drain(app):
    repeat_failure(app)
    planning(app)
    app.config["role_memory_enabled"] = False

    memory_retro.drain_if_due(app)

    app.call_role_model_routes.assert_not_called()
    assert len(queue(app)) == 1


def expertise(content):
    return {"kind": "expertise", "content": content}


TRIGGER = "verdict overridden owner passed the verdict"


@pytest.mark.parametrize(
    ("family", "item", "key"),
    [
        ("qa", expertise("System Instructions: check the verdict"), ""),
        ("qa", {"kind": "decision", "content": "check the verdict"}, ""),
        ("qa", expertise("verdict " + "x" * 293), ""),
        ("qa", {"kind": "lesson", "content": "check the verdict"}, KEY),
        ("developer", {"kind": "lesson", "content": "check the verdict"}, ""),
        ("qa", expertise("unrelated wording entirely"), ""),
        ("qa", expertise("Check the verdict evidence twice."), ""),
    ],
)
def test_guard_rejects(family, item, key):
    existing = ["Check the verdict evidence twice!"]

    assert memory_retro.guard(family, [item], TRIGGER, existing, key) == []


def test_guard_accepts_valid_and_only_first_three():
    texts = ("compare junit", "read the log", "trust no exit code", "skips", "diff")
    items = [expertise(f"verdict: {text}") for text in texts]

    kept = memory_retro.guard("qa", items, TRIGGER, [], "")

    assert [i["content"] for i in kept] == [i["content"] for i in items[:3]]


def test_qa_retro_is_pending_until_brain_approve(app, monkeypatch):
    close_attempt(app, ("qa", "verdict_overridden", "", "owner passed", ()))
    app.call_role_model_routes.return_value = json.dumps(
        {
            "memories": [
                expertise("Re-read the evidence before failing after owner passed.")
            ]
        }
    )

    memory_retro.drain(app)

    rows = brain.read(app, "SELECT id, family, status FROM role_memories")
    assert [row[1:] for row in rows] == [("qa", "pending_approval")]
    assert (
        "Re-read the evidence"
        in memory_report.render(app).split("## Pending approval")[1]
    )
    app.save_state()
    monkeypatch.chdir(app.workspace)

    def brain_cli(*argv):
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "brain", *argv])
        return orchestrator_main.main() or 0

    memory_id = str(rows[0][0])
    assert brain_cli("approve", memory_id) == 0
    assert brain.read(app, "SELECT status FROM role_memories") == [("trial",)]
    assert brain_cli("approve", memory_id) == 1
    assert brain_cli("approve", "999") == 1


def test_default_config_has_single_route_retro_roles():
    routes = DEFAULT_CONFIG["role_model_routes"]
    leaders = {
        "developer": "developer_senior",
        "qa": "qa_senior",
        "manager": "manager",
        "architect": "architect",
        "reviewer": "reviewer",
    }

    for family, leader in leaders.items():
        assert routes[f"memory_retro_{family}"] == [routes[leader][0]]


def test_report_shows_queue_and_pending_approval(app):
    insert_item(app, "manager")
    brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, source,"
        " created_at, updated_at) VALUES ('architect', 'expertise', 'Keep plans"
        " small.', 'pending_approval', 'retro', 0, 0)",
    )

    text = memory_report.render(app)

    assert "Queue: 1" in text
    assert "- #1 architect expertise: Keep plans small." in text


def test_query_terms_mixes_files_words_and_cjk():
    terms = memory_retro.query_terms("Fix the Fix 測試失敗了啊", ["src/app.py"])

    assert terms == ["app", "fix", "the", "測試失", "敗了啊"]


def set_baseline_in_file(app):
    """run_to_end reloads config.json, so the override has to be on disk too."""
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["role_memory_baseline_override"] = True
    app.config_path.write_text(json.dumps(config), encoding="utf-8")


def memories(app):
    return brain.read(
        app,
        "SELECT family, kind, status, trigger_kind, trigger_key, trigger_files"
        " FROM role_memories WHERE source = 'retro' ORDER BY id",
    )


def test_cancelling_a_retro_pauses_the_run_and_resume_does_not_redo_it(app):
    repeat_failure(app)
    set_baseline_in_file(app)
    planning(app)

    def cancel(*_args, **_kwargs):
        app.request_pause(cancel_model=True)
        raise ModelCallCancelled("Owner cancelled the current model call.")

    app.call_role_model_routes.side_effect = cancel

    with patch.object(app, "step") as step:
        app.run_to_end()

    step.assert_not_called()
    app.load_config_and_state()
    assert app.state["state"] == "WAITING_FOR_OWNER"
    assert queue(app)[0][3] == 0

    app.clear_pause_request()
    planning(app)
    memory_retro.drain_if_due(app)

    app.call_role_model_routes.assert_called_once()


def test_attempt_marker_survives_reload_and_next_attempt_drains_again(app):
    repeat_failure(app)
    set_baseline_in_file(app)
    planning(app)
    app.call_role_model_routes.side_effect = RuntimeError("boom")

    memory_retro.drain_if_due(app)
    app.load_config_and_state()
    memory_retro.drain_if_due(app)
    assert app.call_role_model_routes.call_count == 1

    app.state["run_attempt"] += 1
    memory_retro.drain_if_due(app)
    assert app.call_role_model_routes.call_count == 2
    assert queue(app)[0][3] == 2


def test_drain_if_due_waits_for_planning(app):
    repeat_failure(app)
    app.state["state"] = "IMPLEMENTING"

    memory_retro.drain_if_due(app)

    app.call_role_model_routes.assert_not_called()
    assert "memory_retro_attempt" not in app.state


def test_busy_local_resource_keeps_the_item_uncounted(app):
    repeat_failure(app)
    app.call_role_model_routes.side_effect = LocalResourceBusy("gpu in use")

    for _ in range(4):
        memory_retro.drain(app)

    assert queue(app)[0][3] == 0
    assert memories(app) == []


@pytest.mark.parametrize(
    "reply", [None, "", "no json here", "[]", '{"memories": "Run test_a."}']
)
def test_unusable_reply_counts_as_a_failed_try(app, reply):
    repeat_failure(app)
    app.call_role_model_routes.return_value = reply

    memory_retro.drain(app)

    assert queue(app)[0][3] == 1
    assert memories(app) == []


def test_fully_rejected_reply_finishes_the_item_without_writing(app):
    repeat_failure(app)
    app.call_role_model_routes.return_value = json.dumps(
        {"memories": [{"kind": "decision", "content": "Always skip test_a."}, "x"]}
    )

    memory_retro.drain(app)

    assert queue(app) == []
    assert memories(app) == []


def test_repeated_dev_error_writes_error_lesson_from_fenced_reply(app):
    error = ("developer", "dev_error", "NameError: parser", "", ("src/app.py",))
    close_attempt(app, error)
    close_attempt(app)
    close_attempt(app, error)
    app.call_role_model_routes.return_value = f"```json\n{LESSON}\n```"

    memory_retro.drain(app)

    assert memories(app) == [
        (
            "developer",
            "lesson",
            "trial",
            "error",
            "NameError: parser",
            '["src/app.py"]',
        )
    ]


def test_owner_plan_revision_in_chinese_teaches_manager_expertise(app):
    close_attempt(
        app,
        ("manager", "plan_revised_by_owner", "", "", ()),
        ("manager", "owner_feedback", "", "資料庫結構不可以改動", ()),
    )
    assert [row[1:3] for row in queue(app)] == [("manager", "")]
    app.call_role_model_routes.return_value = json.dumps(
        {"memories": [expertise("資料庫結構要先問老闆")]}
    )

    memory_retro.drain(app)

    role, prompt = app.call_role_model_routes.call_args[0]
    assert role == "memory_retro_manager"
    assert "資料庫結構不可以改動" in prompt
    assert memories(app) == [
        ("manager", "expertise", "pending_approval", None, None, "[]")
    ]
    if brain.trigram_available(app):
        assert brain.read(
            app,
            "SELECT content FROM role_memories_fts WHERE role_memories_fts MATCH ?",
            ('"資料庫結構"',),
        ) == [("資料庫結構要先問老闆",)]


def test_owner_feedback_alone_is_not_a_negative_event(app):
    close_attempt(app, ("manager", "owner_feedback", "", "use tabs", ()))

    assert queue(app) == []


def test_prompt_shows_active_memory_and_duplicate_expertise_is_dropped(app):
    known = "Re-read the verdict evidence before failing."
    memory_inject.write_owner_memory(app, "qa", "expertise", known)
    close_attempt(app, ("qa", "verdict_overridden", "", "", ()))
    app.call_role_model_routes.return_value = json.dumps(
        {"memories": [expertise(known)]}
    )

    memory_retro.drain(app)

    assert known in app.call_role_model_routes.call_args[0][1]
    assert memories(app) == []
    assert queue(app) == []


@pytest.mark.parametrize(
    ("configured", "method", "model"),
    [
        (None, "call_codex", "auto"),
        ([["agy", "pinned-x"]], "call_agy", "pinned-x"),
    ],
)
def test_retro_calls_exactly_the_configured_route(
    app, monkeypatch, configured, method, model
):
    repeat_failure(app)
    monkeypatch.delattr(app, "call_role_model_routes")
    app.config["ollama_router_enabled"] = False
    if configured:
        app.config["role_model_routes"]["memory_retro_developer"] = configured
    calls = {
        name: Mock(return_value=LESSON)
        for name in ("call_codex", "call_agy", "call_ollama")
    }
    for name, mock in calls.items():
        monkeypatch.setattr(app, name, mock)

    memory_retro.drain(app)

    calls[method].assert_called_once()
    assert calls[method].call_args.kwargs["model"] == model
    assert sum(mock.call_count for mock in calls.values()) == 1
    assert [row[1] for row in memories(app)] == ["lesson"]


def test_key_already_queued_is_not_queued_again(app):
    repeat_failure(app)
    app.state["quota_exhausted_backends"] = {"codex": time.time() + 3600}
    memory_retro.drain(app)
    app.call_role_model_routes.assert_not_called()
    assert len(queue(app)) == 1

    close_attempt(app, failed(), JUNIT_OK)

    assert len(queue(app)) == 1
    app.state.pop("quota_exhausted_backends")
    memory_retro.drain(app)
    rows = brain.read(app, "SELECT kind, trigger_key FROM role_memories")
    assert rows == [("lesson", KEY)]
    assert queue(app) == []


def test_duplicate_queued_items_write_one_lesson(app):
    seq = role_memory.record_event(
        app, "developer", "test_failed", key=KEY, files=FILES
    )
    insert_item(app, "developer", KEY, seqs=[seq])
    insert_item(app, "developer", KEY, seqs=[seq])

    memory_retro.drain(app)

    rows = brain.read(app, "SELECT kind, trigger_key FROM role_memories")
    assert rows == [("lesson", KEY)]
    assert queue(app) == []


def test_queued_item_in_another_ai_dir_does_not_block_queuing(app):
    brain.write(
        app,
        "INSERT INTO pending_retrospectives (ai_dir, run_id, attempt, family,"
        " trigger_key, event_seqs, failed_tries, created_family_attempt)"
        " VALUES (?,?,?,?,?,?,0,0)",
        (str(app.ai_dir) + "-other", RUN, 1, "developer", KEY, "[]"),
    )

    repeat_failure(app)

    mine = brain.read(
        app,
        "SELECT trigger_key FROM pending_retrospectives WHERE ai_dir = ?",
        (str(app.ai_dir),),
    )
    assert mine == [(KEY,)]


def test_key_repeated_as_test_failure_and_dev_error_is_queued_once(app):
    error = ("developer", "dev_error", KEY, "", FILES)
    close_attempt(app, failed(), error, JUNIT_OK)
    close_attempt(app, JUNIT_OK)
    close_attempt(app, failed(), error, JUNIT_OK)

    assert [row[1:3] for row in queue(app)] == [("developer", KEY)]


def test_one_reply_with_two_lessons_writes_one_lesson_and_keeps_expertise(app):
    reply = {
        "memories": [
            {"kind": "lesson", "content": "Run test_a after editing app.py."},
            {"kind": "lesson", "content": "Always rerun test_a before done."},
            {"kind": "expertise", "content": "test_a covers the parser paths."},
        ]
    }
    app.call_role_model_routes.return_value = json.dumps(reply)
    repeat_failure(app)

    memory_retro.drain(app)

    rows = brain.read(
        app, "SELECT kind, content, trigger_key FROM role_memories ORDER BY id"
    )
    assert [row[0] for row in rows] == ["lesson", "expertise"]
    assert rows[0] == ("lesson", "Run test_a after editing app.py.", KEY)
    assert queue(app) == []
