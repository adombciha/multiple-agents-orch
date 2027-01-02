"""Edge cases of the `doctor` editable-install hint, seen as a user would (refs #187)."""

import copy
import json
from unittest.mock import Mock

import pytest

import orchestrator
from orchestrator import AgentOrchestrator
from orchestrator.core import doctor
from orchestrator.core.config import DEFAULT_CONFIG
from orchestrator.roles import qa
from tests.cli.test_doctor import (
    ALL_DEFAULT_OLLAMA_MODELS,
    _mock_healthy,
    run_doctor_cli,
)
from tests.cli.test_doctor_editable_install import make_pth
from tests.helpers.ai_company import write_ai_company

PTH = "__editable__.pkg-0.1.0.pth"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    workspace = tmp_path / "proj"
    (workspace / "src").mkdir(parents=True)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    return workspace


@pytest.fixture
def git_workspace(ws, monkeypatch):
    def fake_git(cmd, *args, **kwargs):
        if cmd[1] == "rev-parse":
            return Mock(returncode=0, stdout="true\n", stderr="")
        if cmd[1] == "branch":
            return Mock(returncode=0, stdout="main\n", stderr="")
        return Mock(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(orchestrator.subprocess, "run", Mock(side_effect=fake_git))
    write_ai_company(ws)
    (ws / ".ai-company").rename(ws / ".ai-company-proj-main")
    make_pth(ws / ".venv", PTH, f"{ws / 'src'}\n")
    _mock_healthy(monkeypatch)
    return ws


def snapshot(root):
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def test_cli_report_changes_nothing_on_disk(git_workspace, monkeypatch, capsys):
    before = snapshot(git_workspace)

    code, _ = run_doctor_cli(git_workspace, monkeypatch, capsys)

    assert code == 1
    assert snapshot(git_workspace) == before


@pytest.mark.parametrize(
    "override",
    [
        {"use_worktree": False},
        {"test_command": "PYTHONPATH=/somewhere/else python3 -m pytest -q"},
    ],
    ids=["no-worktree", "owner-chose-another-pythonpath"],
)
def test_cli_respects_the_owners_config(git_workspace, monkeypatch, capsys, override):
    path = git_workspace / ".ai-company-proj-main" / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**config, **override}), encoding="utf-8")

    code, out = run_doctor_cli(git_workspace, monkeypatch, capsys)

    assert code == 0, out
    assert "No problems found" in out


def test_config_without_these_keys_uses_the_defaults(ws):
    make_pth(ws / ".venv", PTH, f"{ws / 'src'}\n")

    assert len(doctor.editable_install_findings({}, ws, "CFG")) == 1


@pytest.mark.parametrize(
    "site_packages",
    ["venv/lib/python3.15/site-packages", ".venv/Lib/site-packages"],
    ids=["plain-venv-dir", "windows-layout"],
)
def test_other_venv_layouts_are_scanned(ws, site_packages):
    directory = ws / site_packages
    directory.mkdir(parents=True)
    (directory / PTH).write_bytes(f"{ws / 'src'}\r\n".encode())

    findings = doctor.editable_install_findings(DEFAULT_CONFIG, ws, "CFG")

    assert len(findings) == 1
    assert f"in {site_packages.split('/')[0]} " in findings[0]
    assert "PYTHONPATH=$PWD/src`" in findings[0]


def test_nested_relative_line_gives_a_path_from_the_checkout_root(ws):
    (ws / "packages" / "a" / "src").mkdir(parents=True)
    make_pth(ws / ".venv", PTH, "../../../../packages/a/src\n")

    findings = doctor.editable_install_findings(DEFAULT_CONFIG, ws, "CFG")

    assert len(findings) == 1
    assert "PYTHONPATH=$PWD/packages/a/src`" in findings[0]


def test_source_checkout_inside_the_venv_is_not_reported(ws):
    vcs_checkout = ws / ".venv" / "src" / "dependency"
    vcs_checkout.mkdir(parents=True)
    make_pth(ws / ".venv", PTH, f"{vcs_checkout}\n")

    assert doctor.editable_install_findings(DEFAULT_CONFIG, ws, "CFG") == []


@pytest.mark.parametrize("virtual_env, expected", [(".venv", 1), ("gone", 1), ("", 1)])
def test_virtual_env_value_never_duplicates_or_breaks(
    ws, monkeypatch, virtual_env, expected
):
    make_pth(ws / ".venv", PTH, f"{ws / 'src'}\n")
    monkeypatch.setenv("VIRTUAL_ENV", str(ws / virtual_env) if virtual_env else "")

    findings = doctor.editable_install_findings(DEFAULT_CONFIG, ws, "CFG")

    assert len(findings) == expected


def test_editable_hint_sits_between_cli_and_model_findings(ws, monkeypatch):
    make_pth(ws / ".venv", PTH, f"{ws / 'src'}\n")
    _mock_healthy(monkeypatch, models=ALL_DEFAULT_OLLAMA_MODELS[1:])
    monkeypatch.setattr(
        doctor.shutil, "which", lambda name: None if name == "agy" else name
    )
    config = {**copy.deepcopy(DEFAULT_CONFIG), "ollama_url": "http://localhost:11434"}

    findings = doctor.check(config, "CFG", workspace=ws)

    assert ["CLI not found", "Editable install", "not installed"] == [
        marker
        for finding in findings
        for marker in ("CLI not found", "Editable install", "not installed")
        if marker in finding
    ]


def test_following_the_hint_keeps_pytest_acceptance_verifiable(
    tmp_path, ws, no_git, monkeypatch
):
    """QA proves pytest criteria from verbose output; the advised edit must keep it."""
    write_ai_company(ws)
    make_pth(ws / ".venv", PTH, f"{ws / 'src'}\n")
    app = AgentOrchestrator(ws)
    app.load_config_and_state()
    finding = doctor.editable_install_findings(app.config, ws, "CFG")[0]
    # The owner does exactly what the hint says to the default test_command.
    app.config["test_command"] = f"PYTHONPATH=$PWD/src {app.config['test_command']}"
    app.state["acceptance_criteria"] = [{"kind": "pytest"}]
    run_command = Mock(return_value=(0, ""))
    monkeypatch.setattr(app, "run_command", run_command)
    monkeypatch.setattr(qa, "_record_junit_events", Mock())

    qa._run_test_command(app, "revision")

    command = run_command.call_args.args[0][-1]
    assert " -v" in command or "-v" in finding, (command, finding)
