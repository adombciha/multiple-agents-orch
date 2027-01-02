"""Additional edge cases for JUnit-backed pytest acceptance verification."""

from __future__ import annotations

import shlex
import sys
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

from orchestrator.core import junit_report
from orchestrator.core.state import AgentOrchestrator
from orchestrator.delivery import acceptance

CHECK = "tests/test_x.py::test_y"
CLEAN = '<testcase classname="tests.test_x" name="test_y" file="tests/test_x.py"/>'
OTHER = '<testcase classname="tests.test_x" name="test_z" file="tests/test_x.py"/>'


def _case(child: str) -> str:
    return CLEAN.removesuffix("/>") + f">{child}</testcase>"


def _suite(*cases: str) -> str:
    return "<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>"


def _make_app(
    tmp_path,
    *cases: str,
    has_report: bool = True,
    xml_text: str | None = None,
    junit_meta: dict | None = None,
    prior_records: dict | None = None,
    create_file: bool = True,
):
    workspace = tmp_path / "workspace"
    (workspace / "tests").mkdir(parents=True, exist_ok=True)
    if create_file:
        (workspace / "tests" / "test_x.py").write_text("", encoding="utf-8")
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir(exist_ok=True)
    if xml_text is not None:
        (ai_dir / "junit.xml").write_text(xml_text, encoding="utf-8")
    elif cases or has_report:
        (ai_dir / "junit.xml").write_text(_suite(*cases), encoding="utf-8")
    state = {
        "implementation_approval": {"approval_id": "x"},
        "test_run": {
            "junit": (
                junit_meta
                if junit_meta is not None
                else ({"passed": 1} if has_report else None)
            )
        },
    }
    if prior_records is not None:
        state["acceptance_verification"] = {
            "approval_id": "x",
            "revision": "r",
            "records": dict(prior_records),
        }
    return SimpleNamespace(
        state=state,
        ai_dir=ai_dir,
        agent_workspace=lambda: workspace,
    )


def _record_one(
    app,
    monkeypatch,
    *,
    output: str = "",
    code: int = 0,
    check: str = CHECK,
    command: str = "pytest",
    before: str | None = "r",
):
    item = {"id": "AC-01", "kind": "pytest", "check": check}
    monkeypatch.setattr(acceptance, "_approved", lambda _app: [item])
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")
    acceptance.record_qa(app, command, code, output, before=before)
    return app.state["acceptance_verification"]["records"].get("AC-01")


# --- read_cases & case_outcome ---------------------------------------------


def test_read_cases_returns_none_on_missing_corrupt_or_directory(tmp_path):
    assert junit_report.read_cases(tmp_path / "missing.xml") is None

    bad = tmp_path / "bad.xml"
    bad.write_text("<testsuites><broken", encoding="utf-8")
    assert junit_report.read_cases(bad) is None

    directory = tmp_path / "dir.xml"
    directory.mkdir()
    assert junit_report.read_cases(directory) is None


def test_read_cases_empty_report_returns_empty_list(tmp_path):
    xml = tmp_path / "empty.xml"
    xml.write_text("<testsuites/>", encoding="utf-8")

    assert junit_report.read_cases(xml) == []
    assert junit_report.outcome_counts(xml) == {
        "passed": 0,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
    }
    assert junit_report.failed_node_ids(xml) == []


def test_case_outcome_precedence_for_mixed_duplicate_cases(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "tests" / "test_x.py").write_text("", encoding="utf-8")

    xml = tmp_path / "mixed.xml"
    xml.write_text(
        _suite(_case("<skipped/>"), _case('<error message="teardown failed"/>')),
        encoding="utf-8",
    )
    cases = junit_report.read_cases(xml)
    assert junit_report.case_outcome(cases, workspace, CHECK, False) == (
        "failed",
        "teardown failed",
    )

    xml.write_text(_suite(CLEAN, _case("<skipped/>")), encoding="utf-8")
    cases = junit_report.read_cases(xml)
    assert junit_report.case_outcome(cases, workspace, CHECK, False) == ("skipped", "")


def test_case_outcome_nested_classes_and_subdir_segment_boundary(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "tests" / "test_x.py").write_text("", encoding="utf-8")

    xml = tmp_path / "nested.xml"
    xml.write_text(
        _suite(
            '<testcase classname="tests.test_x.TestOuter.TestInner" name="test_y"/>',
            '<testcase classname="my_tests.test_b" name="test_b"/>',
        ),
        encoding="utf-8",
    )
    cases = junit_report.read_cases(xml)

    assert junit_report.case_outcome(
        cases, workspace, "tests/test_x.py::TestOuter::TestInner::test_y", False
    ) == ("passed", "")
    # "my_tests.test_b" must not match "tests/test_b.py" on a partial segment suffix.
    assert (
        junit_report.case_outcome(cases, workspace, "tests/test_b.py::test_b", True)
        is None
    )


# --- record_qa behaviour ---------------------------------------------------


def test_empty_readable_report_still_rejects_forged_passed_line(tmp_path, monkeypatch):
    app = _make_app(
        tmp_path,
        xml_text="<testsuites/>",
        junit_meta={"passed": 0, "failed": 0, "errors": 0, "skipped": 0},
    )

    record = _record_one(app, monkeypatch, output=f"{CHECK} PASSED")

    assert record is None


def test_corrupt_report_falls_back_to_output_text(tmp_path, monkeypatch):
    app = _make_app(tmp_path, xml_text="<testsuites><truncated", has_report=True)

    record = _record_one(app, monkeypatch, output=f"{CHECK} PASSED")

    assert record["status"] == "passed"
    assert "Judged from the test output text" in record["evidence"]


def test_a_failure_in_either_the_report_or_the_output_fails(tmp_path, monkeypatch):
    # The report holds only the last pytest run: an earlier run's failure is only text.
    text_app = _make_app(tmp_path / "p", CLEAN)
    text_rec = _record_one(
        text_app, monkeypatch, output=f"{CHECK} FAILED\n{CHECK} PASSED", code=0
    )
    assert text_rec["status"] == "failed"
    assert "Judged from the test output text" in text_rec["evidence"]

    fail_app = _make_app(tmp_path / "f", _case('<failure message="real fail"/>'))
    fail_rec = _record_one(fail_app, monkeypatch, output=f"{CHECK} PASSED", code=1)
    assert fail_rec["status"] == "failed"
    assert "JUnit report:" in fail_rec["evidence"]
    assert "real fail" in fail_rec["evidence"]


def test_live_logging_split_output_passes_from_report(tmp_path, monkeypatch):
    output = (
        f"{CHECK} \n"
        "-------------------------------- live log call --------------------------------\n"
        "INFO     app:worker.py:12 running\n"
        "PASSED [100%]\n"
    )
    app = _make_app(tmp_path, CLEAN)

    record = _record_one(app, monkeypatch, output=output)

    assert record["status"] == "passed"
    assert f"JUnit report: {CHECK} passed" in record["evidence"]


def test_exit_code_one_passes_clean_case_and_exit_code_two_records_failure(
    tmp_path, monkeypatch
):
    pass_app = _make_app(tmp_path / "p", CLEAN)
    assert _record_one(pass_app, monkeypatch, code=1)["status"] == "passed"

    fail_app = _make_app(tmp_path / "f", _case('<failure message="bad"/>'))
    assert _record_one(fail_app, monkeypatch, code=2)["status"] == "failed"


def test_prior_failure_gets_needs_recheck_and_prior_pass_is_dropped(
    tmp_path, monkeypatch
):
    failed_app = _make_app(
        tmp_path / "f",
        _case("<skipped/>"),
        prior_records={"AC-01": {"status": "failed", "evidence": "earlier failure"}},
    )
    rec = _record_one(failed_app, monkeypatch, output=f"{CHECK} PASSED")
    assert rec["status"] == "failed"
    assert rec["needs_recheck"] is True

    passed_app = _make_app(
        tmp_path / "p",
        OTHER,
        prior_records={"AC-01": {"status": "passed", "evidence": "earlier pass"}},
    )
    assert _record_one(passed_app, monkeypatch, output=f"{CHECK} PASSED") is None


def test_revision_mismatch_ignores_passing_report(tmp_path, monkeypatch):
    app = _make_app(
        tmp_path,
        CLEAN,
        prior_records={"AC-01": {"status": "failed", "evidence": "old"}},
    )

    rec = _record_one(app, monkeypatch, before="stale-rev")

    assert rec["status"] == "failed"
    assert rec["needs_recheck"] is True


def test_source_statement_survives_500_char_detail_truncation(tmp_path, monkeypatch):
    long_msg = "x" * 700

    no_report = _make_app(tmp_path / "nr", has_report=False)
    rec_nr = _record_one(
        no_report, monkeypatch, output=f"FAILED {CHECK} - {long_msg}", code=1
    )
    assert "Judged from the test output text" in rec_nr["evidence"]
    assert len(rec_nr["evidence"].split("\n", 1)[1]) <= 500

    missing_case = _make_app(tmp_path / "mc", OTHER)
    rec_mc = _record_one(
        missing_case, monkeypatch, output=f"ERROR {CHECK} - {long_msg}", code=1
    )
    assert rec_mc["status"] == "failed"
    assert "Judged from the test output text" in rec_mc["evidence"]
    assert len(rec_mc["evidence"].split("\n", 1)[1]) <= 500

    in_report = _make_app(tmp_path / "ir", _case(f'<failure message="{long_msg}"/>'))
    rec_ir = _record_one(in_report, monkeypatch, code=1)
    assert f"JUnit report: {CHECK} failed:" in rec_ir["evidence"]
    assert len(rec_ir["evidence"].split("\n", 1)[1]) <= 500


def test_ansi_output_and_token_boundaries_for_displayed_subdir_check(
    tmp_path, monkeypatch
):
    case = '<testcase classname="sub.tests.test_b" name="test_b"/>'
    check = "tests/test_b.py::test_b"

    ansi_app = _make_app(tmp_path / "ansi", case, create_file=False)
    rec = _record_one(
        ansi_app,
        monkeypatch,
        check=check,
        output="\x1b[32mtests/test_b.py::test_b\x1b[0m PASSED",
    )
    assert rec["status"] == "passed"

    partial_app = _make_app(tmp_path / "partial", case, create_file=False)
    rec_partial = _record_one(
        partial_app,
        monkeypatch,
        check=check,
        output="other/tests/test_b.py::test_b PASSED\ntests/test_b.py::test_b_extra PASSED",
    )
    assert rec_partial is None


def test_an_ambiguous_id_needs_a_passed_line_not_just_a_mention(tmp_path, monkeypatch):
    app = _make_app(tmp_path, CLEAN)
    copy = app.agent_workspace() / "a" / CHECK.partition("::")[0]
    copy.parent.mkdir(parents=True)
    copy.write_text("", encoding="utf-8")

    skipped = _record_one(app, monkeypatch, output=f"{CHECK} SKIPPED (why) [100%]")
    assert skipped is None

    passed = _record_one(app, monkeypatch, output=f"{CHECK} PASSED [100%]")
    assert passed["status"] == "passed"


def test_read_cases_is_called_once_per_record_qa_and_manual_records_stay(
    tmp_path, monkeypatch
):
    app = _make_app(
        tmp_path,
        CLEAN,
        OTHER,
        prior_records={"AC-03": {"status": "passed", "evidence": "manual ok"}},
    )
    criteria = [
        {"id": "AC-01", "kind": "pytest", "check": CHECK},
        {"id": "AC-02", "kind": "pytest", "check": "tests/test_x.py::test_z"},
        {"id": "AC-03", "kind": "manual", "check": "Manual check"},
    ]
    monkeypatch.setattr(acceptance, "_approved", lambda _app: criteria)
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")
    calls = []
    real_read = junit_report.read_cases

    def spy_read(path):
        calls.append(path)
        return real_read(path)

    monkeypatch.setattr(junit_report, "read_cases", spy_read)

    acceptance.record_qa(app, "pytest", 0, "", before="r")

    assert len(calls) == 1
    records = app.state["acceptance_verification"]["records"]
    assert records["AC-01"]["status"] == "passed"
    assert records["AC-02"]["status"] == "passed"
    assert records["AC-03"] == {"status": "passed", "evidence": "manual ok"}


# --- end to end through QA -------------------------------------------------


def test_multiple_pytest_runs_in_one_command_through_qa(qa_app, monkeypatch):
    ws = qa_app.agent_workspace()
    (ws / "test_a.py").write_text(
        "def test_a_pass():\n    pass\n\ndef test_a_fail():\n    assert False\n",
        encoding="utf-8",
    )
    (ws / "test_b.py").write_text("def test_b_pass():\n    pass\n", encoding="utf-8")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(
        qa_app, "run_command", MethodType(AgentOrchestrator.run_command, qa_app)
    )
    monkeypatch.setattr(qa_app, "call_agent", Mock(return_value="{}"))
    py = shlex.quote(sys.executable)
    qa_app.config["test_command"] = (
        f"{py} -m pytest -v -p no:cacheprovider --rootdir=. test_a.py; "
        f"{py} -m pytest -v -p no:cacheprovider --rootdir=. test_b.py"
    )
    qa_app.state["implementation_approval"] = {"approval_id": "x"}
    criteria = [
        {"id": "AC-01", "kind": "pytest", "check": "test_a.py::test_a_pass"},
        {"id": "AC-02", "kind": "pytest", "check": "test_a.py::test_a_fail"},
        {"id": "AC-03", "kind": "pytest", "check": "test_b.py::test_b_pass"},
    ]
    monkeypatch.setattr(acceptance, "_approved", lambda _app: criteria)
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")

    qa_app.step_testing()

    records = qa_app.state["acceptance_verification"]["records"]
    # First run's pass is not in the final JUnit report, so it stays pending.
    assert "AC-01" not in records
    # First run's visible failure is still recorded from output text.
    assert records["AC-02"]["status"] == "failed"
    assert "Judged from the test output text" in records["AC-02"]["evidence"]
    # Last run's pass is recorded from the JUnit report.
    assert records["AC-03"]["status"] == "passed"
    assert "JUnit report: test_b.py::test_b_pass passed" in records["AC-03"]["evidence"]


def test_project_configured_junitxml_takes_output_text_path_through_qa(
    qa_app, monkeypatch
):
    ws = qa_app.agent_workspace()
    (ws / "pytest.ini").write_text(
        "[pytest]\naddopts = --junitxml=own.xml\n", encoding="utf-8"
    )
    (ws / "test_own.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(
        qa_app, "run_command", MethodType(AgentOrchestrator.run_command, qa_app)
    )
    monkeypatch.setattr(qa_app, "call_agent", Mock(return_value="{}"))
    qa_app.config["test_command"] = (
        f"{shlex.quote(sys.executable)} -m pytest -v -p no:cacheprovider"
        " --rootdir=. test_own.py"
    )
    qa_app.state["implementation_approval"] = {"approval_id": "x"}
    criteria = [{"id": "AC-01", "kind": "pytest", "check": "test_own.py::test_ok"}]
    monkeypatch.setattr(acceptance, "_approved", lambda _app: criteria)
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")

    qa_app.step_testing()

    assert not junit_report.xml_path(qa_app).exists()
    records = qa_app.state["acceptance_verification"]["records"]
    assert records["AC-01"]["status"] == "passed"
    assert "Judged from the test output text" in records["AC-01"]["evidence"]
