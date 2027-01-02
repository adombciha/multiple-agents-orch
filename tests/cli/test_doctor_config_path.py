"""Tests that `doctor` reports the active config path in remediation hints (fixes #195)."""

import copy
from unittest.mock import Mock

import orchestrator
from orchestrator import AgentOrchestrator
from orchestrator.core import doctor
from orchestrator.core.config import DEFAULT_CONFIG
from tests.cli.test_doctor import (
    ALL_DEFAULT_OLLAMA_MODELS,
    run_doctor_cli,
    tags_response,
)
from tests.helpers.ai_company import write_ai_company


def _default_config() -> dict:
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["ollama_url"] = "http://localhost:11434"
    return config


def test_check_names_the_given_config_path(monkeypatch):
    config = _default_config()
    monkeypatch.setattr(
        doctor.shutil,
        "which",
        lambda name: None if name == "agy" else f"/usr/bin/{name}",
    )
    installed = [m for m in ALL_DEFAULT_OLLAMA_MODELS if m != "d3:4b"]
    monkeypatch.setattr(
        doctor.requests,
        "get",
        lambda url, **kwargs: tags_response(installed),
    )

    findings = doctor.check(config, ".ai-company-app-main/config.json")

    assert len(findings) == 2
    assert all(".ai-company-app-main/config.json" in finding for finding in findings)
    assert all(".ai-company/config.json" not in finding for finding in findings)


def test_check_defaults_to_plain_ai_company_path(monkeypatch):
    config = _default_config()
    monkeypatch.setattr(
        doctor.shutil,
        "which",
        lambda name: None if name == "agy" else f"/usr/bin/{name}",
    )
    monkeypatch.setattr(
        doctor.requests,
        "get",
        lambda url, **kwargs: tags_response(ALL_DEFAULT_OLLAMA_MODELS),
    )

    findings = doctor.check(config)

    assert len(findings) == 1
    assert ".ai-company/config.json" in findings[0]


def test_doctor_cli_in_git_workspace_names_branch_config(tmp_path, monkeypatch, capsys):
    def fake_git(cmd, *args, **kwargs):
        if cmd == ["git", "rev-parse", "--is-inside-work-tree"]:
            return Mock(returncode=0, stdout="true\n", stderr="")
        if cmd == ["git", "branch", "--show-current"]:
            return Mock(returncode=0, stdout="main\n", stderr="")
        return Mock(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(orchestrator.subprocess, "run", Mock(side_effect=fake_git))

    app = AgentOrchestrator(tmp_path)
    expected = app.config_path.relative_to(tmp_path)
    assert expected.parts[0] != ".ai-company"

    write_ai_company(tmp_path)
    (tmp_path / ".ai-company").rename(tmp_path / expected.parent)

    monkeypatch.setattr(
        doctor.shutil,
        "which",
        lambda name: None if name == "agy" else f"/usr/bin/{name}",
    )
    monkeypatch.setattr(
        doctor.requests,
        "get",
        lambda url, **kwargs: tags_response(ALL_DEFAULT_OLLAMA_MODELS),
    )

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert str(expected) in out
    assert ".ai-company/config.json" not in out
