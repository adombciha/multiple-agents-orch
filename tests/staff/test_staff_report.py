"""`staff report`: staff share, results, candidates and trials (staff promotion step 3)."""

import itertools
import json

import pytest

from orchestrator.backends import ollama_client
from orchestrator.cli import gui_service
from orchestrator.memory import brain
from orchestrator.staff import staff
from tests.staff.test_staff_promote import mock_ollama, run_cli

M = "granite4.2:8b"
JUNIOR = "developer_junior"
MIDDLE = "developer_middle"
SENIOR = "developer_senior"
NO_ROW = object()
_clock = itertools.count(1000)


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    mock_ollama(monkeypatch, installed={M}, chat={M: {}})
    return initialized_orchestrator


@pytest.fixture
def cli(app, monkeypatch, capsys):
    def run(*argv):
        return run_cli(app, monkeypatch, capsys, *argv)

    return run


def add_result(
    app,
    *,
    run="r1",
    attempt=1,
    key="T1",
    ai_dir=None,
    outcome="completed",
    recorded_at=None,
    status="completed",
    first=(MIDDLE, "ollama", M, 100),
    delivery=(MIDDLE, "ollama", M),
    complexity="routine",
    escalated=False,
    firefighted=False,
    revisions=0,
    fix_task=False,
    detail=None,
):
    ai_dir = str(app.ai_dir) if ai_dir is None else ai_dir
    if outcome is not NO_ROW:
        brain.write(
            app,
            "INSERT OR IGNORE INTO attempts (ai_dir, run_id, attempt, outcome,"
            " recorded_at) VALUES (?, ?, ?, ?, ?)",
            (ai_dir, run, attempt, outcome, recorded_at or next(_clock)),
        )
    if detail is None:
        role, backend, model = delivery or (None, None, None)
        values = {
            "status": status,
            "planned_level": "middle",
            "complexity": complexity,
            "role": role,
            "backend": backend,
            "model": model,
            "escalated": escalated,
            "firefighted": firefighted,
            "revisions": revisions,
            "fix_task": fix_task,
        }
        if first is not None:
            values["first_route"] = list(first)
        detail = json.dumps(values)
    brain.write(
        app,
        "INSERT INTO memory_events (ai_dir, run_id, attempt, family, event_type,"
        " key, files, detail, created_at) VALUES (?, ?, ?, 'developer',"
        " 'task_result', ?, '[]', ?, 0)",
        (ai_dir, run, attempt, key, detail),
    )


def add_many(app, count, prefix, **kwargs):
    for index in range(count):
        add_result(app, key=f"{prefix}{index}", **kwargs)


def add_promotion(app, *, role=SENIOR, model=M, applied_at=500.0, ai_dir=None):
    return brain.write(
        app,
        "INSERT INTO staff_promotions (ai_dir, role, model, from_role,"
        " config_before, config_after, applied_at) VALUES (?, ?, ?, ?, '{}', '{}', ?)",
        (
            str(app.ai_dir) if ai_dir is None else ai_dir,
            role,
            model,
            staff.FROM_ROLE[role],
            applied_at,
        ),
    )


def results(app):
    return staff.load_results(app)[0]


def share(app):
    return staff.share(app, results(app))


def group(app, level="middle", backend="ollama", model=M, complexity="routine"):
    return staff.groups(results(app))[(level, backend, model, complexity)]


def candidates(app):
    return staff.candidates(app, results(app))


def trial(app):
    (only,) = staff.trials(app, results(app))
    return only


# -- staff share ---------------------------------------------------------------


def test_share_counts_ollama_deliveries_and_fallback(app):
    for key in ("T1", "T2", "T3"):
        add_result(app, key=key)
    cloud = (SENIOR, "agy", "gemini-x", 100)
    add_result(app, key="T4", first=cloud, delivery=cloud[:3])
    add_result(app, key="T5", first=cloud, delivery=(SENIOR, "ollama", M))

    result = share(app)

    assert result["latest_1"] == {"ratio": "60% (3/5)", "fallback": 1}
    assert result["latest_20"] == {"ratio": "60% (3/5)", "fallback": 1}
    report = staff.render_report(app)
    assert "60% (3/5)" in report
    assert "fallback deliveries 1" in report


def test_router_ollama_first_senior_counts_in_share(app):
    add_result(app, first=(SENIOR, "ollama", M, 100), delivery=(SENIOR, "ollama", M))

    assert share(app)["latest_1"]["ratio"] == "100% (1/1)"


def test_task_in_non_completed_attempt_does_not_pass(app):
    add_result(app, outcome="abandoned")

    assert share(app)["latest_1"]["ratio"] == "— (0/0)"
    assert group(app) == {"n": 1, "passed": 0, "first_pass": 0, "handoff": 0}


def test_latest_20_window_drops_oldest_of_21_attempts(app):
    cloud = (SENIOR, "agy", "gemini-x", 100)
    add_result(app, run="r0", recorded_at=1.0)
    for index in range(1, 21):
        add_result(
            app,
            run=f"r{index}",
            recorded_at=1.0 + index,
            first=cloud,
            delivery=cloud[:3],
        )

    result = share(app)

    assert result["latest_20"]["ratio"] == "0% (0/20)"
    assert result["latest_1"]["ratio"] == "0% (0/1)"


def test_share_shows_dash_when_no_passed_tasks(app):
    assert share(app)["latest_20"] == {"ratio": "— (0/0)", "fallback": 0}
    add_result(app, status="failed")

    assert share(app)["latest_1"]["ratio"] == "— (0/0)"
    assert share(app)["latest_20"]["ratio"] == "— (0/0)"


# -- reading, deduplication and attribution ------------------------------------


def test_duplicate_task_result_counted_once(app):
    add_result(app)
    add_result(app, status="failed")

    assert group(app) == {"n": 1, "passed": 1, "first_pass": 1, "handoff": 0}


def test_fix_task_excluded(app):
    add_result(app, fix_task=True)

    assert staff.load_results(app) == ([], 0)


def test_missing_first_route_or_bad_json_is_unattributed(app):
    add_result(app, key="T1", first=None)
    add_result(app, key="T2", detail="not json")
    add_result(app, key="T3", detail="[1, 2]")
    add_result(app, key="T4", first=("reviewer", "ollama", M, 100))
    add_result(app, key="T5", first=(MIDDLE, "ollama", M))

    assert staff.load_results(app) == ([], 5)
    assert "Unattributed task results: 5" in staff.render_report(app)


def test_missing_complexity_is_unknown_and_not_in_trials(app):
    add_promotion(app, applied_at=50.0)
    add_result(app, complexity=None, first=(SENIOR, "ollama", M, 100))

    assert group(app, level="senior", complexity="unknown")["n"] == 1
    columns = trial(app)["columns"]
    assert set(columns) == set(staff.COMPLEXITIES)
    assert all(column["after"]["n"] == 0 for column in columns.values())


def test_task_without_attempts_row_counts_in_n_not_passed(app):
    add_result(app, outcome=NO_ROW)

    assert group(app) == {"n": 1, "passed": 0, "first_pass": 0, "handoff": 0}


def test_escalated_from_junior_counts_against_junior_model(app):
    add_result(
        app,
        first=(JUNIOR, "ollama", M, 100),
        delivery=(MIDDLE, "ollama", M),
        escalated=True,
    )

    groups = staff.groups(results(app))
    assert groups == {
        ("junior", "ollama", M, "routine"): {
            "n": 1,
            "passed": 1,
            "first_pass": 0,
            "handoff": 1,
        }
    }


def test_firefighted_counts_as_handoff(app):
    add_result(app, firefighted=True)

    assert group(app)["handoff"] == 1
    assert group(app)["first_pass"] == 0


def test_cloud_delivery_with_resolved_model_name_is_not_handoff(app):
    add_result(
        app,
        first=(SENIOR, "agy", "auto:gemini-neon-medium", 100),
        delivery=(SENIOR, "agy", "gemini-x"),
    )

    counts = group(app, "senior", "agy", "auto:gemini-neon-medium")
    assert counts == {"n": 1, "passed": 1, "first_pass": 1, "handoff": 0}


def test_ollama_delivery_with_other_model_is_handoff(app):
    add_result(app, delivery=(MIDDLE, "ollama", "qwen3:8b"))

    assert group(app)["handoff"] == 1


def test_no_delivery_is_not_handoff(app):
    add_result(app, delivery=None, status="failed")

    assert group(app) == {"n": 1, "passed": 0, "first_pass": 0, "handoff": 0}


# -- candidates ----------------------------------------------------------------


def add_middle_record(app, first_pass, revised, handoffs):
    add_many(app, first_pass, "F")
    add_many(app, revised, "R", revisions=1)
    add_many(app, handoffs, "H", escalated=True)


def test_candidate_listed_with_command_and_senior_record(app):
    add_middle_record(app, 9, 2, 1)
    at_senior = (SENIOR, "ollama", M, 100)
    add_result(app, key="S1", first=at_senior, delivery=at_senior[:3])
    add_result(app, key="S2", first=at_senior, delivery=None, status="failed")

    (candidate,) = candidates(app)

    assert candidate["role"] == SENIOR
    assert candidate["model"] == M
    assert candidate["from_role"] == MIDDLE
    assert candidate["counts"] == {"n": 12, "passed": 12, "first_pass": 9, "handoff": 1}
    assert candidate["at_role"] == {"n": 2, "passed": 1, "first_pass": 1, "handoff": 0}
    command = f"python3 orchestrator.py staff promote {SENIOR} --model {M}"
    assert candidate["command"] == command
    report = staff.render_report(app)
    assert command in report
    assert "passed 1/2" in report


@pytest.mark.parametrize(
    ("first_pass", "revised", "handoffs"),
    [(7, 5, 0), (9, 0, 0), (9, 0, 3)],
    ids=["first-pass-7-of-12", "only-9-tasks", "handoff-3-of-12"],
)
def test_candidate_rejected_below_thresholds(app, first_pass, revised, handoffs):
    add_middle_record(app, first_pass, revised, handoffs)

    assert candidates(app) == []
    assert "No promotion candidates." in staff.render_report(app)


@pytest.mark.parametrize(
    ("first_pass", "revised", "handoffs"),
    [(7, 3, 0), (8, 0, 2)],
    ids=["first-pass-7-of-10", "handoff-2-of-10"],
)
def test_candidate_boundaries_inclusive(app, first_pass, revised, handoffs):
    add_middle_record(app, first_pass, revised, handoffs)

    assert [c["model"] for c in candidates(app)] == [M]


def test_candidate_not_listed_when_senior_already_ollama_on_disk(app):
    add_middle_record(app, 10, 0, 0)
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["backends"][SENIOR] = "ollama"
    app.config_path.write_text(json.dumps(config), encoding="utf-8")

    assert candidates(app) == []


def test_candidate_not_listed_with_active_promotion_here_but_listed_for_other_branch(
    app,
):
    add_middle_record(app, 10, 0, 0)
    add_promotion(app, ai_dir="/elsewhere/.ai-company")

    assert [c["role"] for c in candidates(app)] == [SENIOR]

    add_promotion(app)

    assert candidates(app) == []


# -- trials --------------------------------------------------------------------


def test_trial_columns_by_complexity_with_n(app):
    add_promotion(app, applied_at=500.0)
    after = (SENIOR, "ollama", M, 600)
    add_many(app, 2, "A", first=after, delivery=after[:3])
    add_result(app, key="AM", first=after, delivery=None, complexity="moderate")
    add_many(app, 3, "B", ai_dir="/elsewhere/.ai-company")
    incumbent = (SENIOR, "agy", "gemini-x", 100)
    add_many(app, 2, "I", first=incumbent, delivery=incumbent[:3], revisions=1)

    result = trial(app)

    routine = result["columns"]["routine"]
    assert routine["after"] == {"n": 2, "passed": 2, "first_pass": 2, "handoff": 0}
    assert routine["self_before"] == {
        "n": 3,
        "passed": 3,
        "first_pass": 3,
        "handoff": 0,
    }
    assert routine["incumbent"] == {"n": 2, "passed": 2, "first_pass": 0, "handoff": 0}
    assert result["columns"]["moderate"]["after"]["n"] == 1
    report = staff.render_report(app)
    assert "routine: after passed 2/2, first pass 2/2, handoff 0/2" in report
    assert "incumbent passed 2/2, first pass 0/2, handoff 0/2" in report


def test_trial_insufficient_sample(app):
    add_promotion(app, applied_at=500.0)
    after = (SENIOR, "ollama", M, 600)
    add_many(app, 4, "A", first=after, delivery=after[:3])

    assert "insufficient sample (4/10)" in staff.render_report(app)


def test_trial_no_baseline(app):
    add_promotion(app, applied_at=500.0)

    report = staff.render_report(app)

    assert "self before no baseline" in report
    assert "incumbent no baseline" in report


def test_trial_incumbent_only_current_branch_before_applied_and_role_R(app):
    add_promotion(app, applied_at=500.0)
    before = (SENIOR, "agy", "gemini-x", 100)
    add_result(app, key="here", first=before, delivery=before[:3])
    add_result(
        app, key="other", first=before, delivery=before[:3], ai_dir="/elsewhere/.x"
    )
    later = (SENIOR, "agy", "gemini-x", 600)
    add_result(app, key="later", first=later, delivery=later[:3])
    add_result(app, key="middle", first=(MIDDLE, "agy", "gemini-x", 100), delivery=None)

    assert trial(app)["columns"]["routine"]["incumbent"]["n"] == 1


def test_trial_fallback_count_since_promotion(app):
    add_promotion(app, applied_at=500.0)
    for key, when in (("after", 600), ("before", 100)):
        add_result(
            app,
            key=key,
            first=(SENIOR, "agy", "gemini-x", when),
            delivery=(SENIOR, "ollama", M),
        )

    assert trial(app)["fallback"] == 1
    assert "fallback deliveries since promotion: 1" in staff.render_report(app)


# -- report, CLI and GUI -------------------------------------------------------


def test_report_without_results_says_no_task_results(app):
    report = staff.render_report(app)

    assert report.count("No task results recorded yet.") == 1
    assert "No staff promotions recorded." in report
    assert "Unattributed task results: 0" in report


def test_report_marks_active_promotion_with_set_backend_warning(app):
    promotion_id = add_promotion(app)

    report = staff.render_report(app)

    assert f"Trial of promotion #{promotion_id}: {SENIOR} {M}" in report
    assert "do not change this role with set-backend; use staff revert" in report


def test_cli_report_flags_uninstalled_promoted_model(app, cli, monkeypatch):
    add_promotion(app)

    code, out = cli("staff", "report")
    assert code == 0
    assert "no longer installed" not in out

    monkeypatch.setattr(
        ollama_client, "discover_ollama_chat_models", lambda *a, **k: {}
    )
    code, out = cli("staff", "report")
    assert code == 0
    assert f"{M} is no longer installed in Ollama" in out


def test_cli_report_read_failure_exits_1(app, cli, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("Company memory (brain) read failed: boom")

    monkeypatch.setattr(staff, "render_report", broken)

    code, out = cli("staff", "report")

    assert code == 1
    assert "read failed" in out


def test_promote_warns_not_on_candidate_list_and_applies(app, cli):
    code, out = cli("staff", "promote", SENIOR, "--model", M)

    assert code == 0, out
    assert f"{M} is not on the candidate list for {SENIOR}" in out
    assert staff.active_promotion(app, SENIOR) is not None


def test_promote_candidate_has_no_candidate_warning(app, cli):
    add_middle_record(app, 10, 0, 0)

    code, out = cli("staff", "promote", SENIOR, "--model", M)

    assert code == 0, out
    assert "not on the candidate list" not in out


def test_gui_reports_include_staff(app):
    add_result(app)
    add_promotion(app)

    reports = gui_service.GuiService(app.workspace)._reports()

    assert "Staff share" in reports["staff"]
    assert f"{SENIOR} {M}" in reports["staff"]


def test_gui_staff_report_failure_is_empty_and_warned(app, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    add_result(app)
    monkeypatch.setattr(staff, "render_report", broken)

    reports = gui_service.GuiService(app.workspace)._reports()

    assert reports["staff"] == ""
    assert "Staff report failed: boom" in capsys.readouterr().out


def test_gui_without_config_does_not_create_brain_db(tmp_path):
    reports = gui_service.GuiService(tmp_path)._reports()

    assert reports.get("staff", "") == ""
    assert not (tmp_path / "brain.db").exists()


def test_gui_without_brain_db_does_not_create_it(app):
    # A new workspace file would change the Git impact shown for delivery.
    database = app.workspace / "brain.db"
    assert not database.exists()

    reports = gui_service.GuiService(app.workspace)._reports()

    assert reports.get("staff", "") == ""
    assert not database.exists()


# -- model names longer than the 80 characters task_result keeps ---------------

LONG = (
    "hf.co/unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF:"
    "Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf"
)


def add_long_record(app, monkeypatch):
    """10 first-pass middle tasks of an installed model, stored as role memory does."""
    assert len(LONG) > 80
    mock_ollama(monkeypatch, installed={LONG}, chat={LONG: {}})
    add_many(
        app,
        10,
        "L",
        first=(MIDDLE, "ollama", LONG[:80], 100),
        delivery=(MIDDLE, "ollama", LONG[:80]),
    )


def test_every_promote_command_in_the_report_works_for_a_long_model_name(
    app, cli, monkeypatch
):
    add_long_record(app, monkeypatch)
    code, report = cli("staff", "report")
    assert code == 0
    assert LONG[:80] in report

    prefix = "python3 orchestrator.py "
    for line in report.splitlines():
        if line.strip().startswith(prefix + "staff promote"):
            code, out = cli(*line.strip().removeprefix(prefix).split())
            assert code == 0, out


def test_promoting_a_long_named_candidate_does_not_say_it_is_not_one(
    app, cli, monkeypatch
):
    add_long_record(app, monkeypatch)

    code, out = cli("staff", "promote", SENIOR, "--model", LONG)

    assert code == 0, out
    assert "not on the candidate list" not in out


def test_installed_long_named_promoted_model_is_not_reported_missing(app, monkeypatch):
    mock_ollama(monkeypatch, installed={LONG}, chat={LONG: {}})
    add_promotion(app, model=LONG)

    report = staff.render_report(app, check_installed=True)

    assert "no longer installed" not in report


# -- caller-visible rules not covered above ------------------------------------


def test_cli_report_unreadable_results_fail_instead_of_looking_empty(app, cli):
    brain.write(app, "DROP TABLE memory_events")

    code, out = cli("staff", "report")

    assert code == 1
    assert "read failed" in out
    assert "No task results recorded yet." not in out


def test_gui_staff_report_never_asks_ollama(app, monkeypatch):
    def asked(*args, **kwargs):
        raise AssertionError("the GUI report must not query Ollama")

    add_result(app)
    add_promotion(app)
    monkeypatch.setattr(ollama_client, "discover_ollama_chat_models", asked)
    monkeypatch.setattr(ollama_client, "discover_installed_ollama_models", asked)

    reports = gui_service.GuiService(app.workspace)._reports()

    assert f"{SENIOR} {M}" in reports["staff"]


def test_attempt_without_tasks_still_takes_a_share_window(app):
    add_result(app, run="r1", recorded_at=1.0, ai_dir="/elsewhere/.ai-company")
    brain.write(
        app,
        "INSERT INTO attempts (ai_dir, run_id, attempt, outcome, recorded_at)"
        " VALUES (?, 'r2', 1, 'rejected', 2.0)",
        (str(app.ai_dir),),
    )

    result = share(app)

    assert result["latest_1"]["ratio"] == "— (0/0)"
    assert result["latest_20"]["ratio"] == "100% (1/1)"


def test_same_task_id_in_other_attempts_and_branches_counts_each(app):
    add_result(app)
    add_result(app, attempt=2)
    add_result(app, ai_dir="/elsewhere/.ai-company")

    assert group(app)["n"] == 3


def test_junior_record_proposes_developer_middle(app):
    add_many(
        app,
        10,
        "J",
        first=(JUNIOR, "ollama", M, 100),
        delivery=(JUNIOR, "ollama", M),
    )
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["backends"][MIDDLE] = "agy"
    app.config_path.write_text(json.dumps(config), encoding="utf-8")

    (candidate,) = candidates(app)

    assert (candidate["role"], candidate["from_role"]) == (MIDDLE, JUNIOR)


def test_developer_wide_ollama_backend_on_disk_means_no_candidate(app):
    add_middle_record(app, 10, 0, 0)
    config = json.loads(app.config_path.read_text(encoding="utf-8"))
    config["backends"] = {"developer": "ollama"}
    app.config_path.write_text(json.dumps(config), encoding="utf-8")

    assert candidates(app) == []


def test_candidate_thresholds_follow_the_config(app):
    add_middle_record(app, 2, 1, 0)
    assert candidates(app) == []

    app.config["staff_promotion_min_tasks"] = 3
    app.config["staff_promotion_min_first_pass"] = 0.6

    assert [c["model"] for c in candidates(app)] == [M]
