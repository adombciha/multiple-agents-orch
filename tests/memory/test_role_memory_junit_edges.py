"""Edge cases of role memory step 3: JUnit XML from QA's pytest run."""

from __future__ import annotations

import json
import shlex
import sys
from types import MethodType
from unittest.mock import Mock

import pytest

from orchestrator.core import junit_report
from orchestrator.core.state import AgentOrchestrator
from orchestrator.memory import brain

FAILED_REPORT = json.dumps(
    {
        "status": "FAILED",
        "summary": "A test failed.",
        "findings": [],
        "dependency_install_needed": None,
        "test_command_suggestion": None,
    }
)
EVENTS_SQL = "SELECT event_type, key, files, detail FROM memory_events ORDER BY seq"


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def _suite(*cases):
    return "<testsuites><testsuite>" + "".join(cases) + "</testsuite></testsuites>"


# --- failed_node_ids -------------------------------------------------------


def test_nested_classes_become_separate_node_id_segments(tmp_path):
    xml = _write(
        tmp_path / "j.xml",
        _suite(
            '<testcase classname="tests.test_api.TestA.TestB" name="test_x"'
            ' file="tests/test_api.py"><failure/></testcase>'
        ),
    )
    assert junit_report.failed_node_ids(xml) == [
        ("tests/test_api.py::TestA::TestB::test_x", "tests/test_api.py")
    ]


def test_classname_outside_the_file_module_adds_no_class_segment(tmp_path):
    xml = _write(
        tmp_path / "j.xml",
        _suite(
            '<testcase classname="other.module.TestX" name="test_x"'
            ' file="tests/test_api.py"><failure/></testcase>'
        ),
    )
    assert junit_report.failed_node_ids(xml) == [
        ("tests/test_api.py::test_x", "tests/test_api.py")
    ]


def test_duplicate_failures_are_reported_once_in_first_seen_order(tmp_path):
    case_b = '<testcase classname="t" name="test_b" file="t.py"><failure/></testcase>'
    case_a = '<testcase classname="t" name="test_a" file="t.py"><error/></testcase>'
    xml = _write(tmp_path / "j.xml", _suite(case_b, case_a, case_b, case_a))
    assert junit_report.failed_node_ids(xml) == [
        ("t.py::test_b", "t.py"),
        ("t.py::test_a", "t.py"),
    ]


def test_collection_error_without_name_falls_back_to_classname(tmp_path):
    xml = _write(
        tmp_path / "j.xml",
        _suite('<testcase classname="tests.test_broken" name=""><error/></testcase>'),
    )
    assert junit_report.failed_node_ids(xml) == [("tests.test_broken", "")]


def test_collection_error_with_file_uses_the_file_as_node_id(tmp_path):
    xml = _write(
        tmp_path / "j.xml",
        _suite(
            '<testcase classname="" name="tests.test_broken"'
            ' file="tests/test_broken.py">'
            '<error message="collection failure"/></testcase>'
        ),
    )
    assert junit_report.failed_node_ids(xml) == [
        ("tests/test_broken.py", "tests/test_broken.py")
    ]


def test_nested_collection_error_with_file_uses_the_file_as_node_id(tmp_path):
    xml = _write(
        tmp_path / "j.xml",
        _suite(
            '<testcase classname="" name="tests.sub.test_b2"'
            ' file="tests/sub/test_b2.py">'
            '<error message="collection failure"/></testcase>'
        ),
    )
    assert junit_report.failed_node_ids(xml) == [
        ("tests/sub/test_b2.py", "tests/sub/test_b2.py")
    ]


def test_failing_test_with_empty_classname_keeps_its_name(tmp_path):
    xml = _write(
        tmp_path / "j.xml",
        _suite(
            '<testcase classname="" name="test_x" file="t.py"><failure/></testcase>'
        ),
    )
    assert junit_report.failed_node_ids(xml) == [("t.py::test_x", "t.py")]


def test_report_without_failures_is_an_empty_list_not_none(tmp_path):
    xml = _write(
        tmp_path / "j.xml",
        _suite('<testcase classname="t" name="test_ok" file="t.py"/>'),
    )
    assert junit_report.failed_node_ids(xml) == []


# --- pytest_env --------------------------------------------------------------


@pytest.mark.parametrize("name", junit_report.CONFIG_FILES)
def test_any_config_file_mentioning_junit_disables_the_env(tmp_path, name):
    _write(tmp_path / name, "[pytest]\naddopts = --JUnitXML=reports/out.xml\n")
    assert junit_report.pytest_env(tmp_path, "pytest", {}, tmp_path / "j.xml") is None


def test_unreadable_config_counts_as_not_mentioning_junit(tmp_path):
    (tmp_path / "pytest.ini").mkdir()  # reading a directory raises OSError
    env = junit_report.pytest_env(tmp_path, "pytest", {}, tmp_path / "j.xml")
    assert env is not None


def test_uppercase_junit_option_in_command_counts(tmp_path):
    command = "python -m pytest --JUNIT-XML=out.xml"
    assert junit_report.pytest_env(tmp_path, command, {}, tmp_path / "j.xml") is None


def test_addopts_splits_back_into_exact_pytest_arguments(tmp_path):
    xml = tmp_path / "dir with 'quote' and space" / "junit.xml"
    environ = {"PYTEST_ADDOPTS": "  -k 'a or b'  "}
    env = junit_report.pytest_env(tmp_path, "pytest -q", environ, xml)
    assert shlex.split(env["PYTEST_ADDOPTS"]) == [
        "-k",
        "a or b",
        f"--junitxml={xml}",
        "-o",
        "junit_family=xunit1",
    ]


def test_xml_path_is_in_the_run_directory(initialized_orchestrator):
    app = initialized_orchestrator
    assert junit_report.xml_path(app) == app.ai_dir / "junit.xml"


# --- QA integration ----------------------------------------------------------


def _prepare(app, monkeypatch, command="pytest -q", output="1 failed", xml=None):
    def run_command(cmd, **kwargs):
        if xml is not None:
            _write(app.ai_dir / "junit.xml", xml)
        return 1, output

    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    run = Mock(side_effect=run_command)
    app.state["run_id"] = "run-1"
    app.config["test_command"] = command
    monkeypatch.setattr(app, "run_command", run)
    monkeypatch.setattr(app, "call_agent", Mock(return_value=FAILED_REPORT))
    return run


def test_multiple_failures_are_recorded_in_report_order(qa_app, monkeypatch):
    xml = _suite(
        '<testcase classname="tests.test_a" name="test_one" file="tests/test_a.py">'
        "<failure/></testcase>",
        '<testcase classname="tests.test_broken" name="tests.test_broken">'
        "<error/></testcase>",
    )
    _prepare(qa_app, monkeypatch, xml=xml)

    qa_app.step_testing()

    assert brain.read(qa_app, EVENTS_SQL) == [
        ("test_failed", "tests/test_a.py::test_one", '["tests/test_a.py"]', ""),
        ("test_failed", "tests.test_broken", "[]", ""),
        ("junit_status", "", "[]", "ok"),
    ]


def test_existing_addopts_from_environment_are_kept(qa_app, monkeypatch):
    run = _prepare(qa_app, monkeypatch)
    monkeypatch.setenv("PYTEST_ADDOPTS", "-x")

    qa_app.step_testing()

    addopts = run.call_args.kwargs["env"]["PYTEST_ADDOPTS"]
    assert addopts.startswith("-x ")
    assert shlex.split(addopts)[1] == f"--junitxml={qa_app.ai_dir / 'junit.xml'}"


def test_non_pytest_command_runs_without_env_and_records_missing(qa_app, monkeypatch):
    run = _prepare(qa_app, monkeypatch, command="npm test")

    qa_app.step_testing()

    assert run.call_args.kwargs["env"] is None
    assert "PYTEST_ADDOPTS" not in qa_app.test_results_path.read_text(encoding="utf-8")
    assert brain.read(qa_app, EVENTS_SQL) == [("junit_status", "", "[]", "missing")]


def test_project_config_in_the_worktree_is_respected(qa_app, monkeypatch):
    worktree = qa_app.ai_dir / "worktree"
    worktree.mkdir()
    _write(worktree / "setup.cfg", "[tool:pytest]\naddopts = --junitxml=own.xml\n")
    run = _prepare(qa_app, monkeypatch)

    qa_app.step_testing()

    assert qa_app.agent_workspace() == worktree
    assert run.call_args.kwargs["env"] is None


def test_config_outside_the_worktree_does_not_disable_the_env(qa_app, monkeypatch):
    (qa_app.ai_dir / "worktree").mkdir()
    _write(qa_app.workspace / "pytest.ini", "[pytest]\naddopts = --junitxml=x.xml\n")
    run = _prepare(qa_app, monkeypatch)

    qa_app.step_testing()

    assert "--junitxml=" in run.call_args.kwargs["env"]["PYTEST_ADDOPTS"]


def test_stale_report_that_cannot_be_deleted_stops_qa(qa_app, monkeypatch):
    (qa_app.ai_dir / "junit.xml").mkdir()  # unlink of a directory raises OSError
    run = _prepare(qa_app, monkeypatch)

    with pytest.raises(OSError):
        qa_app.step_testing()

    run.assert_not_called()


def test_unwritable_brain_db_does_not_stop_qa(qa_app, monkeypatch):
    qa_app.config["brain_db"] = "no-such-dir/brain.db"
    xml = _suite(
        '<testcase classname="t" name="test_x" file="t.py"><failure/></testcase>'
    )
    _prepare(qa_app, monkeypatch, xml=xml)
    warnings = []
    monkeypatch.setattr("orchestrator.core.log.log_warning", warnings.append)

    qa_app.step_testing()

    assert qa_app.state["state"] != "TESTING"
    assert any("brain" in message for message in warnings)


def test_qa_failure_no_longer_writes_a_lesson_memory(qa_app, monkeypatch):
    _prepare(qa_app, monkeypatch)

    qa_app.step_testing()

    assert brain.read(qa_app, "SELECT kind FROM memories") == []


def test_docs_only_review_records_no_junit_events(qa_app, monkeypatch):
    run = _prepare(qa_app, monkeypatch)
    _write(qa_app.agent_workspace() / "README.md", "# Title\n")
    qa_app.state["tasks"][0]["target_files"] = ["README.md"]

    qa_app.step_testing()

    run.assert_not_called()
    assert brain.read(qa_app, EVENTS_SQL) == []


def test_real_pytest_run_through_qa_records_its_node_id(qa_app, monkeypatch):
    _prepare(qa_app, monkeypatch)
    monkeypatch.setattr(
        qa_app, "run_command", MethodType(AgentOrchestrator.run_command, qa_app)
    )
    _write(
        qa_app.agent_workspace() / "test_real.py",
        "class TestR:\n    def test_bad(self):\n        assert False\n",
    )
    qa_app.config["test_command"] = (
        f"{shlex.quote(sys.executable)} -m pytest -p no:cacheprovider --rootdir=."
        " test_real.py"
    )

    qa_app.step_testing()

    assert brain.read(qa_app, EVENTS_SQL) == [
        ("test_failed", "test_real.py::TestR::test_bad", '["test_real.py"]', ""),
        ("junit_status", "", "[]", "ok"),
    ]
    assert "PYTEST_ADDOPTS=" in qa_app.test_results_path.read_text(encoding="utf-8")


# --- collection errors (#154) ----------------------------------------------


def test_windows_collection_error_uses_the_file_as_written(tmp_path):
    xml = _write(
        tmp_path / "j.xml",
        _suite(
            '<testcase classname="" name="tests.test_broken"'
            ' file="tests\\test_broken.py"><error/></testcase>'
        ),
    )
    assert junit_report.failed_node_ids(xml) == [
        ("tests\\test_broken.py", "tests\\test_broken.py")
    ]


def test_real_collection_error_through_qa_is_keyed_by_pytest_node_id(
    qa_app, monkeypatch
):
    _prepare(qa_app, monkeypatch)
    monkeypatch.setattr(
        qa_app, "run_command", MethodType(AgentOrchestrator.run_command, qa_app)
    )
    workspace = qa_app.agent_workspace()
    (workspace / "tests" / "sub").mkdir(parents=True, exist_ok=True)
    _write(workspace / "tests" / "sub" / "test_broken.py", "def broken(:\n")
    pytest_args = ["-m", "pytest", "-p", "no:cacheprovider", "--rootdir=."]
    target = "tests/sub/test_broken.py"
    qa_app.config["test_command"] = shlex.join([sys.executable, *pytest_args, target])

    qa_app.step_testing()

    # pytest's own node ID for a module that fails to import is the file path.
    assert brain.read(qa_app, EVENTS_SQL) == [
        ("test_failed", target, f'["{target}"]', ""),
        ("junit_status", "", "[]", "ok"),
    ]
