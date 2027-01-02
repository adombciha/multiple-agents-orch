"""Pytest acceptance criteria are judged from the JUnit report, not printed lines."""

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
PARAMETRISED_TEST = """\
import pytest


@pytest.mark.parametrize('v', ['a::b/c d'])
def test_p(v):
    pass
"""


def _case(child):
    return CLEAN.removesuffix("/>") + f">{child}</testcase>"


def _record(
    tmp_path, monkeypatch, *cases, output="", code=0, check=CHECK, has_report=True
):
    """Run record_qa for one criterion; return its record, or None."""
    workspace = tmp_path / "workspace"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "tests" / "test_x.py").write_text("", encoding="utf-8")
    ai_dir = tmp_path / "ai"
    ai_dir.mkdir()
    (ai_dir / "junit.xml").write_text(
        "<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>",
        encoding="utf-8",
    )
    app = SimpleNamespace(
        state={
            "implementation_approval": {"approval_id": "x"},
            "test_run": {"junit": {"passed": 1} if has_report else None},
        },
        ai_dir=ai_dir,
        agent_workspace=lambda: workspace,
    )
    item = {"id": "AC-01", "kind": "pytest", "check": check}
    monkeypatch.setattr(acceptance, "_approved", lambda _app: [item])
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")
    acceptance.record_qa(app, "pytest", code, output, before="r")
    return app.state["acceptance_verification"]["records"].get("AC-01")


def test_printed_passed_line_does_not_pass_a_test_that_never_ran(tmp_path, monkeypatch):
    record = _record(tmp_path, monkeypatch, OTHER, output=f"{CHECK} PASSED")

    assert record is None


def test_xdist_output_passes_from_the_report(tmp_path, monkeypatch):
    output = f"[gw0] [ 50%] PASSED {CHECK}"

    record = _record(tmp_path, monkeypatch, CLEAN, output=output)

    assert record["status"] == "passed"
    assert f"JUnit report: {CHECK} passed" in record["evidence"]


def test_skipped_case_is_not_a_pass(tmp_path, monkeypatch):
    skipped = _case("<skipped/>")

    record = _record(tmp_path, monkeypatch, skipped, output=f"{CHECK} PASSED")

    assert record is None


@pytest.mark.parametrize(
    "cases",
    [
        (_case('<error message="teardown boom"/>'),),
        (CLEAN, _case('<error message="teardown boom"/>')),
    ],
)
def test_teardown_error_fails_the_criterion(tmp_path, monkeypatch, cases):
    record = _record(tmp_path, monkeypatch, *cases, code=1)

    assert record["status"] == "failed"
    assert "teardown boom" in record["evidence"]


@pytest.mark.parametrize(
    "case, code", [(CLEAN, 2), (_case("<failure/>"), 126), (_case("<failure/>"), 127)]
)
def test_exit_code_limits_still_apply(tmp_path, monkeypatch, case, code):
    assert _record(tmp_path, monkeypatch, case, code=code) is None


def test_docs_only_run_ignores_an_old_report(tmp_path, monkeypatch):
    output = "Read 1 Markdown target(s)."

    record = _record(tmp_path, monkeypatch, CLEAN, output=output, has_report=False)

    assert record is None


def test_without_a_report_the_evidence_says_it_came_from_output_text(
    tmp_path, monkeypatch
):
    output = f"{CHECK} PASSED"

    record = _record(tmp_path, monkeypatch, output=output, has_report=False)

    assert record["status"] == "passed"
    assert "Judged from the test output text" in record["evidence"]


def test_failure_line_still_counts_when_the_report_lacks_the_test(
    tmp_path, monkeypatch
):
    output = f"FAILED {CHECK} - boom"

    record = _record(tmp_path, monkeypatch, OTHER, output=output, code=1)

    assert record["status"] == "failed"
    assert "Judged from the test output text" in record["evidence"]


def test_inherited_test_method_matches_by_class_name(tmp_path, monkeypatch):
    case = (
        '<testcase classname="tests.test_x.TestA" name="test_i" file="tests/base.py"/>'
    )
    check = "tests/test_x.py::TestA::test_i"

    record = _record(tmp_path, monkeypatch, case, check=check)

    assert record["status"] == "passed"


# --- real pytest reports ---------------------------------------------------


def _run_pytest(tmp_path, cwd, *args):
    """Run real pytest offline; return its output and report testcases."""
    xml = tmp_path / "report.xml"
    env = {k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}
    command = [sys.executable, "-m", "pytest", "-v", "-p", "no:cacheprovider"]
    command += [f"--junitxml={xml}", "-o", "junit_family=xunit1", *args]
    done = subprocess.run(
        command, cwd=cwd, env=env, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout, junit_report.read_cases(xml)


def _tree(root, *names):
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        text = "def test_b():\n    pass\n" if path.suffix == ".py" else "[pytest]\n"
        path.write_text(text, encoding="utf-8")


def _status(cases, workspace, node_id, printed_pass=False):
    result = junit_report.case_outcome(cases, workspace, node_id, printed_pass)
    return result and result[0]


def test_run_from_a_subdirectory_with_the_rootdir_at_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    _tree(workspace, "pytest.ini", "sub/tests/test_b.py")

    output, cases = _run_pytest(tmp_path, workspace / "sub", "tests")

    assert _status(cases, workspace, "sub/tests/test_b.py::test_b") == "passed"
    assert "tests/test_b.py::test_b PASSED" in output
    assert _status(cases, workspace, "tests/test_b.py::test_b", True) == "passed"
    assert _status(cases, workspace, "tests/test_b.py::test_b") is None


def test_rootdir_in_a_subdirectory_of_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    _tree(workspace, "sub/pytest.ini", "sub/tests/test_b.py")

    _, cases = _run_pytest(tmp_path, workspace, "sub")

    assert _status(cases, workspace, "sub/tests/test_b.py::test_b") == "passed"


def test_same_path_at_the_workspace_makes_the_report_id_ambiguous(tmp_path):
    workspace = tmp_path / "ws"
    _tree(workspace, "sub/pytest.ini", "sub/tests/test_b.py", "tests/test_b.py")

    _, cases = _run_pytest(tmp_path, workspace, "sub")

    assert _status(cases, workspace, "sub/tests/test_b.py::test_b") is None


def test_same_path_in_a_sibling_directory_makes_the_report_id_ambiguous(tmp_path):
    workspace = tmp_path / "ws"
    _tree(workspace, "a/pytest.ini", "a/tests/test_b.py", "b/tests/test_b.py")

    _, cases = _run_pytest(tmp_path, workspace, "a")

    assert _status(cases, workspace, "b/tests/test_b.py::test_b") is None


def test_a_subdirectory_copy_does_not_pass_a_criterion_at_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    _tree(workspace, "a/pytest.ini", "a/tests/test_b.py", "tests/test_b.py")
    check = "tests/test_b.py::test_b"

    output, cases = _run_pytest(tmp_path, workspace, "a")
    printed = f"\n{check} PASSED" in output
    assert _status(cases, workspace, check, printed) is None

    output, cases = _run_pytest(tmp_path, workspace, "--rootdir=.", "tests")
    printed = f"\n{check} PASSED" in output
    assert _status(cases, workspace, check, printed) == "passed"


def test_a_directory_named_like_the_workspace_makes_the_report_id_ambiguous(tmp_path):
    workspace = tmp_path / "app"
    _tree(workspace, "pytest.ini", "tests/test_b.py", "app/tests/test_b.py")

    _, cases = _run_pytest(tmp_path, workspace, "app/tests")

    assert _status(cases, workspace, "tests/test_b.py::test_b") is None


def test_rootdir_above_the_workspace(tmp_path):
    workspace = tmp_path / "ws"
    _tree(tmp_path, "pytest.ini", "ws/tests/test_b.py")

    _, cases = _run_pytest(tmp_path, workspace, "tests")

    assert _status(cases, workspace, "tests/test_b.py::test_b") == "passed"


def test_parametrised_id_needs_an_exact_match(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "test_p.py").write_text(PARAMETRISED_TEST, encoding="utf-8")

    _, cases = _run_pytest(tmp_path, workspace, "--rootdir=.", "test_p.py")

    assert _status(cases, workspace, "test_p.py::test_p[a::b/c d]") == "passed"
    assert _status(cases, workspace, "test_p.py::test_p") is None


# --- end to end through QA -------------------------------------------------


def test_forged_passed_line_does_not_pass_a_criterion_through_qa(qa_app, monkeypatch):
    forged, ran = "test_real.py::test_never_ran", "test_real.py::test_ran"
    (qa_app.agent_workspace() / "test_real.py").write_text(
        f"def test_ran():\n    print('\\n{forged} PASSED')\n", encoding="utf-8"
    )
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setattr(
        qa_app, "run_command", MethodType(AgentOrchestrator.run_command, qa_app)
    )
    monkeypatch.setattr(qa_app, "call_agent", Mock(return_value="{}"))
    qa_app.config["test_command"] = (
        f"{shlex.quote(sys.executable)} -m pytest -v -s -p no:cacheprovider"
        " --rootdir=. test_real.py"
    )
    qa_app.state["implementation_approval"] = {"approval_id": "x"}
    criteria = [
        {"id": "AC-01", "kind": "pytest", "check": forged},
        {"id": "AC-02", "kind": "pytest", "check": ran},
    ]
    monkeypatch.setattr(acceptance, "_approved", lambda _app: criteria)
    monkeypatch.setattr(acceptance, "_revision", lambda _app: "r")

    qa_app.step_testing()

    assert f"{forged} PASSED" in qa_app.test_results_path.read_text(encoding="utf-8")
    records = qa_app.state["acceptance_verification"]["records"]
    assert list(records) == ["AC-02"]
    assert records["AC-02"]["status"] == "passed"
