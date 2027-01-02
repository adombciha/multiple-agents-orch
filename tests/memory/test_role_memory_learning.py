"""Role memory step 11: learned memories are injected, judged per attempt, promoted or retired."""

import argparse
import json
import sys
import time
from unittest.mock import Mock

import pytest

from orchestrator.cli import brain_cli
from orchestrator.cli import main as orchestrator_main
from orchestrator.core.errors import developer_error_key
from orchestrator.memory import brain, memory_inject, memory_report, role_memory

RUN = "run-1"
KEY = "tests/test_a.py::test_x"
TRIGGER_FILE = "src/app.py"
LESSON_TEXT = "Run test_a after editing app.py."
JUNIT_OK = ("developer", "junit_status", "", "ok", ())
TEST_PASSED = ("developer", "test_passed", KEY, "", ("tests/test_a.py",))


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
        Mock(return_value='{"memories": []}'),
    )
    set_task(initialized_orchestrator, [TRIGGER_FILE])
    return initialized_orchestrator


def set_task(app, files, description="Refactor the parser module"):
    app.state["tasks"] = [
        {
            "id": "T1",
            "description": description,
            "target_files": list(files),
            "status": "pending",
        }
    ]
    app.state["active_task_id"] = "T1"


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
    return ("developer", "test_failed", key, "", ("tests/test_a.py",))


def add_memory(
    app,
    *,
    kind="lesson",
    status="trial",
    family="developer",
    content=LESSON_TEXT,
    key=KEY,
    trigger_kind="test",
    files=(TRIGGER_FILE,),
    created=None,
):
    now = time.time() if created is None else created
    memory_id = brain.write(
        app,
        "INSERT INTO role_memories (family, kind, content, status, trigger_kind,"
        " trigger_key, trigger_files, source, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,'retro',?,?)",
        (
            family,
            kind,
            content,
            status,
            trigger_kind if kind == "lesson" else None,
            key if kind == "lesson" else None,
            json.dumps(list(files) if kind == "lesson" else []),
            now,
            now,
        ),
    )
    memory_inject.sync_fts(app)
    return memory_id


def prompt(app, role="developer_junior"):
    return memory_inject.system_prompt_for(app, role, "SYS") or ""


def memory(app, memory_id):
    rows = brain.read(
        app,
        "SELECT status, injected_attempts, helped, not_helped, retired_reason"
        " FROM role_memories WHERE id = ?",
        (memory_id,),
    )
    return dict(
        zip(
            ("status", "injected", "helped", "not_helped", "reason"),
            rows[0],
            strict=True,
        )
    )


def injections(app):
    return brain.read(
        app,
        "SELECT ai_dir, run_id, attempt, memory_id, first_seq FROM memory_injections",
    )


def inject_and_close(app, *events):
    assert LESSON_TEXT in prompt(app)
    close_attempt(app, *events)


def test_lesson_not_injected_before_baseline_and_injected_with_override(app):
    app.config["role_memory_baseline_override"] = False
    mid = add_memory(app)

    assert LESSON_TEXT not in prompt(app)
    assert injections(app) == []

    app.config["role_memory_baseline_override"] = True
    text = prompt(app)

    assert "提醒（參考）：" in text and LESSON_TEXT in text
    assert [row[:4] for row in injections(app)] == [(str(app.ai_dir), RUN, 1, mid)]


def test_lesson_injected_only_on_file_overlap_or_retry(app):
    add_memory(app)
    set_task(app, ["src/other.py"])

    assert LESSON_TEXT not in prompt(app)

    role_memory.record_event(app, "developer", "test_failed", key=KEY)
    assert LESSON_TEXT in prompt(app)

    app.state["run_attempt"] = 2
    set_task(app, [TRIGGER_FILE])
    assert LESSON_TEXT in prompt(app)


def test_injection_first_seq_is_max_event_seq_and_kept(app):
    add_memory(app)
    role_memory.record_event(app, "developer", "junit_status", detail="ok")
    seq = role_memory.record_event(app, "qa", "plan_rejected")

    prompt(app)
    assert injections(app)[0][4] == seq

    role_memory.record_event(app, "developer", "junit_status", detail="ok")
    prompt(app)
    assert [row[4] for row in injections(app)] == [seq]


def test_test_lesson_helped_when_junit_ok_after_injection_and_key_did_not_fail(app):
    mid = add_memory(app)

    inject_and_close(app, TEST_PASSED, JUNIT_OK)

    assert memory(app, mid)["helped"] == 1
    assert memory(app, mid)["not_helped"] == 0
    assert memory(app, mid)["injected"] == 1


def test_test_lesson_not_judged_when_tests_did_not_run(app):
    mid = add_memory(app)

    inject_and_close(app)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (0, 0, 1)


def test_failure_before_injection_is_not_counted_as_not_helped(app):
    mid = add_memory(app)
    set_task(app, ["src/other.py"])
    role_memory.record_event(app, "developer", "test_failed", key=KEY)

    inject_and_close(app, TEST_PASSED, JUNIT_OK)

    assert memory(app, mid)["not_helped"] == 0
    assert memory(app, mid)["helped"] == 1


def test_failure_after_injection_counts_not_helped(app):
    mid = add_memory(app)

    inject_and_close(app, failed())

    assert memory(app, mid)["not_helped"] == 1


def test_promoted_after_three_injections_with_helped_two_more(app):
    mid = add_memory(app)

    for _ in range(2):
        inject_and_close(app, TEST_PASSED, JUNIT_OK)
    assert memory(app, mid)["status"] == "trial"

    inject_and_close(app, TEST_PASSED, JUNIT_OK)
    row = memory(app, mid)
    assert (row["status"], row["helped"], row["injected"]) == ("active", 3, 3)


def test_trial_expires_after_six_injections_without_promotion(app):
    mid = add_memory(app)

    for _ in range(5):
        inject_and_close(app)
    assert memory(app, mid)["status"] == "trial"

    inject_and_close(app)
    row = memory(app, mid)
    assert (row["status"], row["reason"]) == ("retired", "expired")


def test_retired_by_evidence_when_not_helped_exceeds_helped_by_two(app):
    mid = add_memory(app)

    for _ in range(2):
        inject_and_close(app, failed())

    row = memory(app, mid)
    assert (row["status"], row["reason"]) == ("retired", "evidence")


def test_retired_key_not_queued_and_restore_unblocks(app):
    mid = add_memory(app, status="retired")
    set_task(app, ["src/other.py"])
    close_attempt(app, failed(), JUNIT_OK)
    close_attempt(app, JUNIT_OK)
    close_attempt(app, failed(), JUNIT_OK)

    queued = brain.read(
        app, "SELECT 1 FROM pending_retrospectives WHERE trigger_key = ?", (KEY,)
    )
    assert queued == []
    set_task(app, [TRIGGER_FILE])
    assert LESSON_TEXT not in prompt(app)

    assert brain_cli.restore(app, argparse.Namespace(id=mid)) is None

    row = memory(app, mid)
    assert row == {
        "status": "trial",
        "injected": 0,
        "helped": 0,
        "not_helped": 0,
        "reason": None,
    }
    assert LESSON_TEXT in prompt(app)


def test_restore_refuses_unknown_and_non_retired(app, capsys):
    trial = add_memory(app)
    decision = memory_inject.write_owner_memory(app, "qa", "decision", "Use pytest.")

    assert brain_cli.restore(app, argparse.Namespace(id=999)) == 1
    assert "No role memory with id 999." in capsys.readouterr().out
    assert brain_cli.restore(app, argparse.Namespace(id=trial)) == 1
    assert f"Role memory #{trial} is not retired." in capsys.readouterr().out
    assert brain_cli.restore(app, argparse.Namespace(id=decision)) == 1


def _ollama_only(app):
    routes = app.config["role_model_routes"]
    app.config["role_model_routes"] = {
        role: (
            [["ollama", "qwen"]]
            if role_memory.family_of(role) == "developer"
            else entries
        )
        for role, entries in routes.items()
    }
    app.config["role_model_routes"].setdefault("developer_junior", [["ollama", "q"]])


def test_ollama_budget_drops_expertise_first_and_keeps_decisions(app):
    _ollama_only(app)
    assert memory_inject.family_budget(app.config, "developer") == 2000
    decisions = [f"Decision {n}: " + "d" * 570 for n in range(3)]
    for text in decisions:
        memory_inject.write_owner_memory(app, "developer", "decision", text)
    lesson_text = "Lesson: " + "l" * 92
    lesson = add_memory(app, content=lesson_text)
    expertise = add_memory(
        app, kind="expertise", status="active", content="parser module " + "e" * 200
    )

    text = prompt(app)
    block = text[text.index("[ROLE_MEMORY]") :]

    assert all(decision in text for decision in decisions)
    assert lesson_text in text
    assert "parser module " + "e" * 200 not in text
    assert len(block) <= 2000
    dropped = brain.read(
        app,
        "SELECT key FROM memory_events WHERE event_type = 'memory_dropped'",
    )
    assert dropped == [(str(expertise),)]
    report = memory_report.render(app)
    section = report[report.index("## Dropped from prompt") :]
    assert f"- developer #{expertise}:" in section
    assert [row[3] for row in injections(app)] == [lesson]


def test_dropped_memory_event_recorded_once_per_attempt(app):
    _ollama_only(app)
    memory_inject.write_owner_memory(app, "developer", "decision", "d" * 1960)
    add_memory(app, kind="expertise", status="active", content="parser module tips")

    prompt(app)
    prompt(app)

    dropped = brain.read(
        app, "SELECT 1 FROM memory_events WHERE event_type = 'memory_dropped'"
    )
    assert len(dropped) == 1


def test_expertise_injected_by_task_terms_and_pending_approval_never(app, monkeypatch):
    dev = "Keep parser module changes small and covered by a unit test."
    add_memory(app, kind="expertise", status="active", content=dev)
    qa_text = "Check the parser output against fixtures."
    add_memory(
        app, kind="expertise", status="pending_approval", family="qa", content=qa_text
    )
    app.request_path.write_text("Refactor the parser module.", encoding="utf-8")

    text = prompt(app)
    assert "經驗（參考）：" in text and dev in text
    assert qa_text not in prompt(app, "qa_senior")

    monkeypatch.setattr(brain, "trigram_available", lambda _orch: False)
    assert dev in prompt(app)


def test_list_enforceable_lists_active_lessons_with_trigger_key(app, capsys):
    active = add_memory(app, status="active", content="Active lesson text")
    add_memory(app, content="Trial lesson text", key="other::key")
    add_memory(app, kind="expertise", status="active", content="Active expertise")
    args = argparse.Namespace(
        role=None, kind=None, status=None, all=False, enforceable=True
    )

    assert brain_cli.list_memories(app, args) is None

    out = capsys.readouterr().out
    assert f"#{active} " in out and "Active lesson text" in out
    assert "Trial lesson text" not in out and "Active expertise" not in out
    parser = orchestrator_main._build_parser()
    assert parser.parse_args(["brain", "list", "--enforceable"]).enforceable is True
    assert parser.parse_args(["brain", "restore", "3"]).id == 3


def test_attempt_records_learned_enabled(app):
    close_attempt(app)
    app.config["role_memory_baseline_override"] = False
    close_attempt(app)

    rows = brain.read(app, "SELECT learned_enabled FROM attempts ORDER BY attempt")
    assert rows == [(1,), (0,)]


def test_report_lists_upgrade_candidates(app):
    mid = add_memory(app, status="active")

    report = memory_report.render(app)

    section = report[report.index("## Upgrade candidates") :]
    assert f"- #{mid} developer: {LESSON_TEXT} ({KEY})" in section


# --- error lessons ---

ERROR = "Task T1 produced incomplete file changes."


def add_error_lesson(app, **kwargs):
    return add_memory(
        app, trigger_kind="error", key=developer_error_key(ERROR), **kwargs
    )


def test_error_lesson_not_helped_when_the_developer_error_repeats(app):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)

    role_memory.record_task_error(app, app.state["tasks"][0], ERROR)
    close_attempt(app)

    assert (memory(app, mid)["helped"], memory(app, mid)["not_helped"]) == (0, 1)


@pytest.mark.parametrize(
    ("status", "files", "helped"),
    [
        ("completed", TRIGGER_FILE, 1),
        ("completed", "src/other.py", 0),
        ("pending", TRIGGER_FILE, 0),
    ],
)
def test_error_lesson_helped_only_by_a_completed_task_on_its_files(
    app, status, files, helped
):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)
    app.state["tasks"][0].update(status=status, target_files=[files])
    if status == "completed":
        role_memory.record_task_completed(app, app.state["tasks"][0])

    close_attempt(app, JUNIT_OK)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (helped, 0, 1)


def test_error_lesson_not_judged_by_a_task_completed_before_injection(app):
    done = {"id": "T0", "target_files": [TRIGGER_FILE], "status": "completed"}
    retry = {"id": "T1", "target_files": ["src/other.py"], "status": "pending"}
    app.state["tasks"] = [done, retry]
    app.state["active_task_id"] = "T1"
    role_memory.record_task_completed(app, done)
    role_memory.record_task_error(app, retry, ERROR)
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)

    close_attempt(app)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (0, 0, 1)


def test_error_lesson_helped_by_a_task_completed_after_injection(app):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)
    role_memory.record_task_completed(app, app.state["tasks"][0])

    close_attempt(app)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (1, 0, 1)


def record_raw_completion(app, files_json):
    brain.write(
        app,
        "INSERT INTO memory_events (ai_dir, run_id, attempt, family, event_type, key,"
        " files, detail, created_at)"
        " VALUES (?,?,?,'developer','task_completed','T1',?,'',?)",
        (str(app.ai_dir), RUN, int(app.state["run_attempt"]), files_json, time.time()),
    )


@pytest.mark.parametrize(
    "files_json",
    ["not json", '{"src/app.py": 1}', '"src/app.py"', "[1, null]", None],
)
def test_error_lesson_ignores_a_completion_with_corrupt_files(app, files_json):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)
    record_raw_completion(app, files_json)

    close_attempt(app)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (0, 0, 1)


def test_error_lesson_with_corrupt_trigger_files_is_not_judged(app):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)
    brain.write(
        app, "UPDATE role_memories SET trigger_files = 'oops' WHERE id = ?", (mid,)
    )
    role_memory.record_task_completed(app, app.state["tasks"][0])

    close_attempt(app)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (0, 0, 1)


def test_error_lesson_helped_when_a_completion_shares_one_trigger_file(app):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)
    task = {"id": "T2", "target_files": ["src/other.py", TRIGGER_FILE]}
    role_memory.record_task_completed(app, task)

    close_attempt(app)

    assert memory(app, mid)["helped"] == 1


def test_error_lesson_not_helped_when_the_error_repeats_after_a_completion(app):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)
    role_memory.record_task_completed(app, app.state["tasks"][0])
    role_memory.record_task_error(app, app.state["tasks"][0], ERROR)

    close_attempt(app)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"]) == (0, 1)


def test_error_lesson_not_helped_by_completed_task_state_without_an_event(app):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)
    app.state["tasks"][0]["status"] = "completed"

    close_attempt(app)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (0, 0, 1)


def test_error_lesson_ignores_a_completion_from_another_attempt(app):
    mid = add_error_lesson(app)
    assert LESSON_TEXT in prompt(app)
    app.state["run_attempt"] = 2
    role_memory.record_task_completed(app, app.state["tasks"][0])
    app.state["run_attempt"] = 1

    close_attempt(app)

    assert memory(app, mid)["helped"] == 0


def test_record_task_completed_without_a_run_records_nothing(app):
    app.state.pop("run_id")

    assert role_memory.record_task_completed(app, app.state["tasks"][0]) is None
    assert brain.read(app, "SELECT 1 FROM memory_events") == []


def test_test_lesson_not_judged_when_the_junit_report_is_missing(app):
    mid = add_memory(app)

    inject_and_close(app, ("developer", "junit_status", "", "missing", ()))

    assert (memory(app, mid)["helped"], memory(app, mid)["not_helped"]) == (0, 0)


# --- expertise verdicts ---

EXPERTISE = "Keep parser module changes small."


def add_expertise(app, family="developer", **kwargs):
    kwargs.setdefault("status", "trial")
    return add_memory(app, kind="expertise", family=family, content=EXPERTISE, **kwargs)


@pytest.mark.parametrize(
    ("family", "role", "event", "verdict"),
    [
        ("developer", "developer_junior", None, (1, 0)),
        ("developer", "developer_junior", ("developer", "dev_error"), (0, 1)),
        ("developer", "developer_junior", ("qa", "verdict_overridden"), (1, 0)),
        ("qa", "qa_senior", ("qa", "verdict_overridden"), (0, 1)),
        ("manager", "manager", ("manager", "plan_revised_by_owner"), (0, 1)),
        ("manager", "manager", ("manager", "owner_feedback"), (0, 1)),
    ],
)
def test_expertise_is_judged_by_its_own_family_negative_events(
    app, family, role, event, verdict
):
    mid = add_expertise(app, family)
    app.request_path.write_text("Refactor the parser module.", encoding="utf-8")
    assert EXPERTISE in prompt(app, role)

    if event:
        role_memory.record_event(app, event[0], event[1], key="k", detail="", files=())
    app.state["delivery"] = {"delivered": True}
    role_memory.record_outcome(app, app.state, "start")

    assert (memory(app, mid)["helped"], memory(app, mid)["not_helped"]) == verdict


def test_expertise_not_judged_when_the_attempt_is_reset_right_after_injection(app):
    mid = add_expertise(app)
    assert EXPERTISE in prompt(app)

    role_memory.record_outcome(app, app.state, "reset")

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (0, 0, 1)


# --- judging rules ---


def test_a_second_reset_of_the_same_attempt_does_not_judge_again(app):
    mid = add_memory(app)
    assert LESSON_TEXT in prompt(app)
    role_memory.record_event(app, "developer", "test_passed", key=KEY)
    role_memory.record_event(app, "developer", "junit_status", detail="ok")

    role_memory.record_outcome(app, app.state, "reset")
    role_memory.record_outcome(app, app.state, "reset")

    assert (memory(app, mid)["helped"], memory(app, mid)["injected"]) == (1, 1)


def test_attempt_without_injection_does_not_change_the_counts(app):
    mid = add_memory(app)
    inject_and_close(app, TEST_PASSED, JUNIT_OK)

    close_attempt(app, failed(), JUNIT_OK)

    row = memory(app, mid)
    assert (row["helped"], row["not_helped"], row["injected"]) == (1, 0, 1)


def test_archiving_judges_the_previous_run_not_the_current_one(app):
    mid = add_memory(app)
    assert LESSON_TEXT in prompt(app)
    role_memory.record_event(app, "developer", "test_passed", key=KEY)
    role_memory.record_event(app, "developer", "junit_status", detail="ok")
    previous = dict(app.state)
    app.state.update(run_id="run-2", run_attempt=1)

    role_memory.record_outcome(app, previous, "start")

    assert (memory(app, mid)["helped"], memory(app, mid)["injected"]) == (1, 1)


def test_memory_forgotten_mid_attempt_is_not_judged(app):
    mid = add_memory(app)
    assert LESSON_TEXT in prompt(app)
    assert brain_cli.forget(app, argparse.Namespace(id=mid)) is None

    close_attempt(app, failed(), JUNIT_OK)

    row = memory(app, mid)
    assert (row["status"], row["reason"], row["injected"]) == ("retired", "owner", 0)


def test_promoted_lesson_is_still_retired_when_it_stops_working(app):
    mid = add_memory(app)
    for _ in range(3):
        inject_and_close(app, TEST_PASSED, JUNIT_OK)
    assert memory(app, mid)["status"] == "active"

    for _ in range(4):
        inject_and_close(app, failed())
    assert memory(app, mid)["status"] == "active"

    inject_and_close(app, failed())
    row = memory(app, mid)
    assert (row["status"], row["reason"]) == ("retired", "evidence")


def test_owner_expertise_is_injected_after_the_baseline_but_never_scored(app):
    mid = memory_inject.write_owner_memory(app, "developer", "expertise", EXPERTISE)
    memory_inject.sync_fts(app)
    app.config["role_memory_baseline_override"] = False
    assert EXPERTISE not in prompt(app)
    app.config["role_memory_baseline_override"] = True
    assert EXPERTISE in prompt(app)
    before = memory(app, mid)

    close_attempt(app, failed())
    close_attempt(app, failed())

    assert memory(app, mid) == before


# --- selection ---


def test_lessons_put_retry_first_and_take_one_trial_and_three_in_total(app):
    add_memory(app, status="trial", content="trial old", key="k1", created=1)
    add_memory(app, status="trial", content="trial new", key="k2", created=2)
    add_memory(app, status="active", content="active a", key="k3", created=3)
    add_memory(app, status="active", content="active b", key="k4", created=4)
    add_memory(app, status="active", content="active c", key="k5", created=5)
    add_memory(app, status="active", content="retry one", key=KEY, created=9, files=())
    add_memory(app, status="pending_approval", content="waiting", key="k6")
    add_memory(app, status="retired", content="retired one", key="k7")
    role_memory.record_event(app, "developer", "test_failed", key=KEY)

    text = prompt(app)

    bullets = [line[2:] for line in text.splitlines() if line.startswith("- ")]
    assert bullets == ["retry one", "trial old", "active a"]


def test_budget_drops_trial_lessons_then_the_newest_active_lesson(app):
    _ollama_only(app)
    memory_inject.write_owner_memory(app, "developer", "decision", "d" * 1700)
    trial = add_memory(app, content="T" * 200, key="k1", created=1)
    old = add_memory(app, status="active", content="O" * 200, key="k2", created=2)
    new = add_memory(app, status="active", content="N" * 200, key="k3", created=3)

    text = prompt(app)

    assert "d" * 1700 in text and "O" * 200 in text
    assert "T" * 200 not in text and "N" * 200 not in text
    dropped = brain.read(
        app,
        "SELECT key FROM memory_events WHERE event_type = 'memory_dropped'"
        " ORDER BY seq",
    )
    assert dropped == [(str(trial),), (str(new),)]
    assert [row[3] for row in injections(app)] == [old]


def test_without_a_run_only_decisions_are_injected(app):
    add_memory(app)
    memory_inject.write_owner_memory(app, "developer", "decision", "Use pytest.")
    del app.state["run_id"]

    text = prompt(app)

    assert "Use pytest." in text and LESSON_TEXT not in text
    assert injections(app) == []


def test_disabled_role_memory_injects_nothing_but_still_records_the_switch(app):
    add_memory(app)
    app.config["role_memory_enabled"] = False

    assert LESSON_TEXT not in prompt(app)
    assert injections(app) == []
    close_attempt(app)

    assert brain.read(app, "SELECT learned_enabled FROM attempts") == [(1,)]


# --- owner commands ---


def test_restore_and_enforceable_list_work_through_the_cli(app, monkeypatch, capsys):
    mid = add_memory(app, status="retired")
    other = add_memory(app, status="active", content="Promoted one", key="other")

    def cli(*argv):
        app.save_state()
        monkeypatch.chdir(app.workspace)
        monkeypatch.setattr(sys, "argv", ["orchestrator.py", "brain", *argv])
        code = orchestrator_main.main() or 0
        return code, capsys.readouterr().out

    code, out = cli("restore", str(mid))
    assert code == 0 and f"Restored role memory #{mid}" in out
    assert memory(app, mid)["status"] == "trial"
    assert cli("restore", str(mid))[0] == 1

    code, out = cli("list", "--enforceable")
    assert code == 0 and f"#{other} " in out and f"#{mid} " not in out
    assert "Promoted one" not in cli("list", "--enforceable", "--role", "qa")[1]


def test_restore_reports_a_failed_write(app, monkeypatch, capsys):
    mid = add_memory(app, status="retired")
    monkeypatch.setattr(brain, "write", Mock(return_value=None))

    assert brain_cli.restore(app, argparse.Namespace(id=mid)) == 1

    out = capsys.readouterr().out
    assert "Could not change the role memory" in out and "Restored" not in out
