"""QA records failing pytest node IDs from a JUnit XML report as role memory events."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from orchestrator.core import junit_report
from orchestrator.memory import brain

NODE = "tests/test_api.py::TestX::test_timeout[1]"
FAILING_XML = """<testsuites><testsuite>
<testcase classname="tests.test_api.TestX" name="test_timeout[1]" file="tests/test_api.py">
<failure message="boom"/></testcase>
</testsuite></testsuites>"""


def test_pytest_env_appends_junitxml_for_pytest_command(tmp_path):
    xml = tmp_path / "ai dir" / "junit.xml"
    env = junit_report.pytest_env(tmp_path, "pytest -q && ruff check .", {}, xml)
    assert env == {"PYTEST_ADDOPTS": f"'--junitxml={xml}' -o junit_family=xunit1"}


def test_pytest_env_keeps_existing_addopts_first(tmp_path):
    xml = tmp_path / "junit.xml"
    env = junit_report.pytest_env(tmp_path, "pytest", {"PYTEST_ADDOPTS": "-x"}, xml)
    assert env["PYTEST_ADDOPTS"].startswith("-x ")
    assert f"--junitxml={xml}" in env["PYTEST_ADDOPTS"]


@pytest.mark.parametrize(
    "command,environ,pyproject",
    [
        ("pytest", {}, '[tool.pytest.ini_options]\naddopts = "--junitxml=out.xml"'),
        ("pytest", {"PYTEST_ADDOPTS": "--junit-xml=out.xml"}, None),
        ("pytest --junitxml=out.xml", {}, None),
    ],
)
def test_pytest_env_none_when_junitxml_already_set(
    tmp_path, command, environ, pyproject
):
    if pyproject:
        (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    xml = tmp_path / "junit.xml"
    assert junit_report.pytest_env(tmp_path, command, environ, xml) is None


def test_pytest_env_none_for_non_pytest_command(tmp_path):
    assert junit_report.pytest_env(tmp_path, "npm test", {}, tmp_path / "j.xml") is None


def test_failed_node_ids_builds_class_and_param_ids(tmp_path):
    xml = tmp_path / "junit.xml"
    xml.write_text(
        """<testsuites><testsuite>
<testcase classname="tests.test_api.TestX" name="test_timeout[1]" file="tests/test_api.py"><failure/></testcase>
<testcase classname="tests.test_api" name="test_mod" file="tests/test_api.py"><error/></testcase>
<testcase classname="tests.test_api" name="test_ok" file="tests/test_api.py"/>
<testcase classname="tests.test_api" name="test_skip" file="tests/test_api.py"><skipped/></testcase>
</testsuite></testsuites>""",
        encoding="utf-8",
    )
    assert junit_report.failed_node_ids(xml) == [
        (NODE, "tests/test_api.py"),
        ("tests/test_api.py::test_mod", "tests/test_api.py"),
    ]


def test_failed_node_ids_names_collection_errors_without_file(tmp_path):
    xml = tmp_path / "junit.xml"
    xml.write_text(
        '<testsuite><testcase classname="" name="tests.test_broken"><error/></testcase>'
        "</testsuite>",
        encoding="utf-8",
    )
    assert junit_report.failed_node_ids(xml) == [("tests.test_broken", "")]


def test_failed_node_ids_none_when_missing_or_corrupt(tmp_path):
    xml = tmp_path / "junit.xml"
    assert junit_report.failed_node_ids(xml) is None
    xml.write_text("<testsuite", encoding="utf-8")
    assert junit_report.failed_node_ids(xml) is None


def test_real_pytest_report_yields_the_pytest_node_id(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    project = tmp_path / "pro ject"
    (project / "tests").mkdir(parents=True)
    (project / "tests" / "test_api.py").write_text(
        "import pytest\n\n\nclass TestX:\n"
        "    @pytest.mark.parametrize('value', [1])\n"
        "    def test_timeout(self, value):\n"
        "        assert False\n",
        encoding="utf-8",
    )
    xml = project / "junit.xml"
    env = junit_report.pytest_env(project, "pytest", os.environ, xml)

    subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--rootdir=."],
        cwd=project,
        env={**os.environ, **env},
        capture_output=True,
        timeout=60,
        check=False,
    )

    assert junit_report.failed_node_ids(xml) == [(NODE, "tests/test_api.py")]


def _run_qa(app, monkeypatch, output, xml_text):
    def run_command(cmd, **kwargs):
        if xml_text is not None:
            (app.ai_dir / "junit.xml").write_text(xml_text, encoding="utf-8")
        return 1, output

    # This suite may itself run under QA, which sets PYTEST_ADDOPTS with --junitxml.
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    run = Mock(side_effect=run_command)
    report = json.dumps(
        {
            "status": "FAILED",
            "summary": "A test failed.",
            "findings": [],
            "dependency_install_needed": None,
            "test_command_suggestion": None,
        }
    )
    app.state["run_id"] = "run-1"
    app.config["test_command"] = "pytest -q"
    monkeypatch.setattr(app, "run_command", run)
    monkeypatch.setattr(app, "call_agent", Mock(return_value=report))
    app.step_testing()
    events = brain.read(
        app,
        "SELECT event_type, key, files, detail FROM memory_events ORDER BY seq",
    )
    return run, events


def test_qa_records_failed_node_ids_as_events(qa_app, monkeypatch):
    run, events = _run_qa(qa_app, monkeypatch, f"FAILED {NODE}", FAILING_XML)

    assert "--junitxml=" in run.call_args.kwargs["env"]["PYTEST_ADDOPTS"]
    assert events == [
        ("test_failed", NODE, json.dumps(["tests/test_api.py"]), ""),
        ("junit_status", "", "[]", "ok"),
    ]
    assert "PYTEST_ADDOPTS=" in qa_app.test_results_path.read_text(encoding="utf-8")


def test_qa_deletes_stale_junit_xml_and_records_missing(qa_app, monkeypatch):
    (qa_app.ai_dir / "junit.xml").write_text(FAILING_XML, encoding="utf-8")

    _, events = _run_qa(qa_app, monkeypatch, "1 failed", None)

    assert events == [("junit_status", "", "[]", "missing")]


def test_qa_environment_dependency_records_no_test_failed(qa_app, monkeypatch):
    output = (
        "ImportError while importing test module app.py\n"
        "ModuleNotFoundError: No module named 'requests'"
    )

    _, events = _run_qa(qa_app, monkeypatch, output, FAILING_XML)

    assert events == [("junit_status", "", "[]", "environment")]


@pytest.mark.parametrize("env", [{"PYTEST_ADDOPTS": "x"}, None])
def test_run_command_passes_env_to_subprocess(
    initialized_orchestrator, monkeypatch, env
):
    run = Mock(return_value=Mock(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr("orchestrator.core.state.subprocess.run", run)

    initialized_orchestrator.run_command(["true"], env=env)

    passed = run.call_args.kwargs["env"]
    if env is None:
        assert passed is None
    else:
        assert passed["PYTEST_ADDOPTS"] == "x"
        assert "PATH" in passed


def test_run_command_with_progress_passes_env(initialized_orchestrator):
    code, output = initialized_orchestrator.run_command(
        ["bash", "-c", "echo $PYTEST_ADDOPTS"],
        env={"PYTEST_ADDOPTS": "from-env"},
        progress_path=initialized_orchestrator.test_results_path,
    )
    assert code == 0 and "from-env" in output
