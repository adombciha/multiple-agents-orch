"""Caller-facing and real-pytest edge cases for JUnit-backed acceptance checks."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from orchestrator.core import junit_report
from orchestrator.core.state import AgentOrchestrator
from orchestrator.delivery import acceptance

CHECK = "tests/test_x.py::test_y"
CLEAN = '<testcase classname="tests.test_x" name="test_y" file="tests/test_x.py"/>'
OTHER = '<testcase classname="tests.test_x" name="test_z" file="tests/test_x.py"/>'

OUTCOMES_TEST = """\
import pytest


@pytest.mark.skip(reason="not on this host")
def test_skipped():
    pass


@pytest.mark.xfail(reason="known issue")
def test_xfail():
    assert False


@pytest.mark.xfail(strict=True, reason="unexpectedly fixed")
def test_xpass_strict():
    assert True


@pytest.fixture
def broken_setup():
    raise RuntimeError("setup boom")


def test_setup_error(broken_setup):
    pass


@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError("teardown boom")


def test_teardown_error(broken_teardown):
    pass


@pytest.mark.parametrize("label", ["a+b.(c)*?", "測試::值"])
def test_special(label):
    if label.startswith("測試"):
        pytest.fail("中文失敗")
"""

LIVE_LOG_TEST = """\
import logging


def test_logged():
    logging.getLogger(__name__).info("line between node id and status")
    assert True
"""


def _suite(*cases: str, wrapped: bool = True) -> str:
    body = "<testsuite>" + "".join(cases) + "</testsuite>"
    return f"<testsuites>{body}</testsuites>" if wrapped else body


def _make_app(
    tmp_path,
    *,
    xml_text: str | None = None,
    test_run: dict | None = None,
    include_test_run: bool = True,
    prior_records: dict | None = None,
):
    workspace = tmp_path / "workspace"
    (workspace / "tests").mkdir(parents=True, exist_ok=True)
    (workspace / "tests" / "test_x.py").write_text("", encoding="utf-8")
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir(exist_ok=True)
    if xml_text is not None:
        (ai_dir / "junit.xml").write_text(xml_text, encoding="utf-8")
    state: dict = {"implementation_approval": {"approval_id": "x"}}
    if include_test_run:
        state["test_run"] = {"junit": {"passed": 1}} if test_run is None else test_run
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


def _record_one(app, monkeypatch, *, output="", code=0, check=CHECK):
    item = {"id": "AC-01", "kind": "pytest", "check": check}
    monkeypatch.setattr(acceptance, "_approved", lambda _app: [item])
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")
    acceptance.record_qa(app, "pytest", code, output, before="r")
    return app.state["acceptance_verification"]["records"].get("AC-01")


# --- ElementTree falsiness & XML shapes ------------------------------------


@pytest.mark.parametrize("tag", ["failure", "error"])
@pytest.mark.parametrize("code", [0, 1])
def test_empty_failure_or_error_element_still_fails(tmp_path, monkeypatch, tag, code):
    case = CLEAN.removesuffix("/>") + f"><{tag}/></testcase>"
    app = _make_app(tmp_path, xml_text=_suite(case))

    record = _record_one(app, monkeypatch, output=f"{CHECK} PASSED", code=code)

    assert record["status"] == "failed"
    assert f"JUnit report: {CHECK} failed" in record["evidence"]


def test_bare_testsuite_root_and_multiple_suites_are_read(tmp_path, monkeypatch):
    bare = _make_app(tmp_path / "bare", xml_text=_suite(CLEAN, wrapped=False))
    assert _record_one(bare, monkeypatch)["status"] == "passed"

    multi_xml = (
        "<testsuites>"
        f"<testsuite>{OTHER}</testsuite>"
        f"<testsuite>{CLEAN}</testsuite>"
        "</testsuites>"
    )
    multi = _make_app(tmp_path / "multi", xml_text=multi_xml)
    assert _record_one(multi, monkeypatch)["status"] == "passed"


# --- Missing test_run / missing XML fallback -------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"include_test_run": False, "xml_text": _suite(CLEAN)},
        {"test_run": {}, "xml_text": _suite(CLEAN)},
        {"test_run": {"junit": {"passed": 1}}, "xml_text": None},
    ],
)
def test_absent_test_run_or_deleted_xml_uses_output_text(tmp_path, monkeypatch, kwargs):
    app = _make_app(tmp_path, **kwargs)

    # Without a recorded junit report, even a clean stale XML must not pass it.
    assert _record_one(app, monkeypatch, output="") is None

    record = _record_one(app, monkeypatch, output=f"{CHECK} PASSED")
    assert record["status"] == "passed"
    assert "Judged from the test output text" in record["evidence"]


@pytest.mark.parametrize(
    "output, code",
    [
        (f"{CHECK} PASSED", 2),
        (f"FAILED {CHECK} - boom", 126),
        (f"FAILED {CHECK} - boom", 127),
    ],
)
def test_no_report_still_respects_exit_code_limits(tmp_path, monkeypatch, output, code):
    app = _make_app(tmp_path, test_run={"junit": None})

    assert _record_one(app, monkeypatch, output=output, code=code) is None


# --- Missing from readable report: failure precedence & exit codes ---------


@pytest.mark.parametrize(
    "output, code",
    [
        (f"{CHECK} ERROR", 1),
        (f"FAILED {CHECK} - boom", 2),
        (f"{CHECK} PASSED\nFAILED {CHECK} - boom", 1),
    ],
)
def test_missing_from_report_records_visible_failure_over_pass_line(
    tmp_path, monkeypatch, output, code
):
    app = _make_app(tmp_path, xml_text=_suite(OTHER))

    record = _record_one(app, monkeypatch, output=output, code=code)

    assert record["status"] == "failed"
    assert "Judged from the test output text" in record["evidence"]


def test_prior_failure_clears_on_report_pass_and_stays_on_forged_pass(
    tmp_path, monkeypatch
):
    prior = {"AC-01": {"status": "failed", "evidence": "earlier failure"}}

    forged_app = _make_app(
        tmp_path / "forged", xml_text=_suite(OTHER), prior_records=prior
    )
    kept = _record_one(forged_app, monkeypatch, output=f"{CHECK} PASSED")
    assert kept["status"] == "failed"
    assert kept["needs_recheck"] is True

    fixed_app = _make_app(
        tmp_path / "fixed", xml_text=_suite(CLEAN), prior_records=prior
    )
    cleared = _record_one(fixed_app, monkeypatch, code=0)
    assert cleared["status"] == "passed"
    assert "needs_recheck" not in cleared
    assert f"JUnit report: {CHECK} passed" in cleared["evidence"]


# --- Matching precision & dot-slash paths ----------------------------------


def test_class_and_param_mismatch_does_not_cross_match(tmp_path):
    ws = tmp_path / "ws"
    (ws / "tests").mkdir(parents=True)
    (ws / "tests" / "test_x.py").write_text("", encoding="utf-8")
    xml = tmp_path / "report.xml"
    xml.write_text(
        _suite(
            '<testcase classname="tests.test_x.TestA" name="test_m" file="tests/test_x.py"/>',
            '<testcase classname="tests.test_x" name="test_p" file="tests/test_x.py"/>',
        ),
        encoding="utf-8",
    )
    cases = junit_report.read_cases(xml)

    assert (
        junit_report.case_outcome(cases, ws, "tests/test_x.py::TestB::test_m", False)
        is None
    )
    assert (
        junit_report.case_outcome(cases, ws, "tests/test_x.py::test_m", False) is None
    )
    assert junit_report.case_outcome(
        cases, ws, "tests/test_x.py::TestA::test_m", False
    ) == (
        "passed",
        "",
    )
    assert (
        junit_report.case_outcome(cases, ws, "tests/test_x.py::test_p[1]", False)
        is None
    )
    assert junit_report.case_outcome(
        cases, ws, "./tests/test_x.py::TestA::test_m", False
    ) == (
        "passed",
        "",
    )
    assert junit_report.case_outcome(cases, ws, "./tests/test_x.py::test_p", False) == (
        "passed",
        "",
    )


def test_mixed_criteria_batch_keeps_each_result_independent(tmp_path, monkeypatch):
    app = _make_app(
        tmp_path,
        xml_text=_suite(
            '<testcase classname="tests.test_x" name="test_ok"/>',
            '<testcase classname="tests.test_x" name="test_bad"><failure message="nope"/></testcase>',
            '<testcase classname="tests.test_x" name="test_skip"><skipped/></testcase>',
        ),
        prior_records={"AC-06": {"status": "passed", "evidence": "manual ok"}},
    )
    criteria = [
        {"id": "AC-01", "kind": "pytest", "check": "tests/test_x.py::test_ok"},
        {"id": "AC-02", "kind": "pytest", "check": "tests/test_x.py::test_bad"},
        {"id": "AC-03", "kind": "pytest", "check": "tests/test_x.py::test_skip"},
        {"id": "AC-04", "kind": "pytest", "check": "tests/test_x.py::test_ghost"},
        {"id": "AC-05", "kind": "pytest", "check": "tests/test_x.py::test_early"},
        {"id": "AC-06", "kind": "manual", "check": "Manual check"},
    ]
    output = (
        "tests/test_x.py::test_skip PASSED\n"
        "tests/test_x.py::test_ghost PASSED\n"
        "FAILED tests/test_x.py::test_early - early boom\n"
    )
    monkeypatch.setattr(acceptance, "_approved", lambda _app: criteria)
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")

    acceptance.record_qa(app, "pytest", 1, output, before="r")

    records = app.state["acceptance_verification"]["records"]
    assert set(records) == {"AC-01", "AC-02", "AC-05", "AC-06"}
    assert records["AC-01"]["status"] == "passed"
    assert records["AC-02"]["status"] == "failed"
    assert "nope" in records["AC-02"]["evidence"]
    assert records["AC-05"]["status"] == "failed"
    assert "Judged from the test output text" in records["AC-05"]["evidence"]
    assert records["AC-06"] == {"status": "passed", "evidence": "manual ok"}


# --- Real pytest reports ---------------------------------------------------


def test_real_pytest_outcomes_and_special_param_ids(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "tests" / "test_o.py").write_text(OUTCOMES_TEST, encoding="utf-8")
    xml = tmp_path / "report.xml"
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-v",
            "-p",
            "no:cacheprovider",
            "--rootdir=.",
            f"--junitxml={xml}",
            "-o",
            "junit_family=xunit1",
            "tests/test_o.py",
        ],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 1, done.stdout + done.stderr
    cases = junit_report.read_cases(xml)

    def outcome(node_id):
        return junit_report.case_outcome(cases, workspace, node_id, False)

    assert outcome("tests/test_o.py::test_skipped")[0] == "skipped"
    assert outcome("tests/test_o.py::test_xfail")[0] == "skipped"
    assert outcome("tests/test_o.py::test_xpass_strict")[0] == "failed"
    assert outcome("tests/test_o.py::test_setup_error")[0] == "failed"
    assert "setup boom" in outcome("tests/test_o.py::test_setup_error")[1]
    assert outcome("tests/test_o.py::test_teardown_error")[0] == "failed"
    assert "teardown boom" in outcome("tests/test_o.py::test_teardown_error")[1]
    assert outcome("tests/test_o.py::test_special[a+b.(c)*?]") == ("passed", "")
    # pytest ASCII-escapes non-ASCII parametrize IDs in both stdout and JUnit XML.
    failed_zh = outcome(r"tests/test_o.py::test_special[\u6e2c\u8a66::\u503c]")
    assert failed_zh[0] == "failed"
    assert "中文失敗" in failed_zh[1]


# --- End to end through QA -------------------------------------------------


def test_real_pytest_live_logging_passes_through_qa(qa_app, monkeypatch):
    (qa_app.agent_workspace() / "test_live.py").write_text(
        LIVE_LOG_TEST, encoding="utf-8"
    )
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(
        qa_app, "run_command", MethodType(AgentOrchestrator.run_command, qa_app)
    )
    monkeypatch.setattr(qa_app, "call_agent", Mock(return_value="{}"))
    qa_app.config["test_command"] = (
        f"{shlex.quote(sys.executable)} -m pytest -v -p no:cacheprovider"
        " -o log_cli=true -o log_cli_level=INFO --rootdir=. test_live.py"
    )
    qa_app.state["implementation_approval"] = {"approval_id": "x"}
    criteria = [{"id": "AC-01", "kind": "pytest", "check": "test_live.py::test_logged"}]
    monkeypatch.setattr(acceptance, "_approved", lambda _app: criteria)
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")

    qa_app.step_testing()

    results = qa_app.test_results_path.read_text(encoding="utf-8")
    assert "line between node id and status" in results
    records = qa_app.state["acceptance_verification"]["records"]
    assert records["AC-01"]["status"] == "passed"
    assert (
        "JUnit report: test_live.py::test_logged passed" in records["AC-01"]["evidence"]
    )


def test_docs_only_step_testing_ignores_stale_junit_xml(qa_app, monkeypatch):
    ws = qa_app.agent_workspace()
    (ws / "README.md").write_text("# Updated\n", encoding="utf-8")
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "tests" / "test_x.py").write_text("", encoding="utf-8")
    (qa_app.ai_dir / "junit.xml").write_text(_suite(CLEAN), encoding="utf-8")
    qa_app.state["tasks"][0]["target_files"] = ["README.md"]
    qa_app.state["implementation_approval"] = {"approval_id": "x"}
    criteria = [{"id": "AC-01", "kind": "pytest", "check": CHECK}]
    monkeypatch.setattr(acceptance, "_approved", lambda _app: criteria)
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")
    monkeypatch.setattr(qa_app, "call_agent", Mock(return_value="{}"))

    qa_app.step_testing()

    assert qa_app.state["test_run"]["junit"] is None
    assert qa_app.state["acceptance_verification"]["records"] == {}
