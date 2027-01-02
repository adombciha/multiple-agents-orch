"""Offline tests for `doctor` checking the multi-agents-guard agy plugin."""

from __future__ import annotations

import pytest
import requests

from orchestrator.core import doctor
from tests.cli.test_doctor import (
    ALL_DEFAULT_OLLAMA_MODELS,
    run_doctor_cli,
    tags_response,
)
from tests.helpers.ai_company import write_ai_company


@pytest.fixture(autouse=True)
def guard_plugin_installed():
    """Override the conftest fixture so these tests control plugin lookup."""
    yield


def _mock_healthy(monkeypatch, *, missing_clis=(), models=ALL_DEFAULT_OLLAMA_MODELS):
    monkeypatch.setattr(
        doctor.shutil,
        "which",
        lambda name: None if name in missing_clis else f"/usr/bin/{name}",
    )
    monkeypatch.setattr(
        doctor.requests,
        "get",
        lambda url, **kwargs: tags_response(models),
    )


def test_missing_guard_plugin_is_reported_when_agy_is_configured(
    tmp_path, no_git, monkeypatch
):
    config, _ = write_ai_company(tmp_path)
    _mock_healthy(monkeypatch)
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: tmp_path / "absent")

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "multi-agents-guard" in findings[0]
    assert "reviewer" in findings[0]
    assert f"`agy plugin install {doctor.GUARD_SOURCE}`" in findings[0]
    assert (doctor.GUARD_SOURCE / "hooks.json").is_file()


def test_doctor_cli_exits_1_when_guard_plugin_missing(
    tmp_path, no_git, monkeypatch, capsys
):
    write_ai_company(tmp_path)
    _mock_healthy(monkeypatch)
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: tmp_path / "absent")

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert "DOCTOR FINDINGS" in out
    assert "multi-agents-guard" in out


def test_installed_guard_plugin_reports_nothing(tmp_path, no_git, monkeypatch):
    config, _ = write_ai_company(tmp_path)
    _mock_healthy(monkeypatch)
    plugin_dir = tmp_path / "installed-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "hooks.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: plugin_dir)

    assert doctor.check(config) == []


def test_no_guard_finding_without_agy_routes(tmp_path, monkeypatch):
    _mock_healthy(monkeypatch)
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: tmp_path / "absent")
    raw_config = {
        "ollama_url": "http://127.0.0.1:11434",
        "ollama_router_enabled": False,
        "role_model_routes": {"reviewer": [["codex", "gpt-x"]]},
    }

    findings = doctor.check(raw_config)

    assert all("multi-agents-guard" not in item for item in findings)


def test_no_guard_finding_when_agy_cli_missing(tmp_path, no_git, monkeypatch):
    config, _ = write_ai_company(tmp_path)
    _mock_healthy(monkeypatch, missing_clis=("agy",))
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: tmp_path / "absent")

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "`agy` CLI not found" in findings[0]
    assert all("multi-agents-guard" not in item for item in findings)


def test_guard_finding_survives_unreachable_ollama(tmp_path, no_git, monkeypatch):
    config, _ = write_ai_company(tmp_path)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: tmp_path / "absent")

    def fail_get(url, **kwargs):
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(doctor.requests, "get", fail_get)

    findings = doctor.check(config)

    assert any("multi-agents-guard" in item for item in findings)
    assert any("Cannot reach Ollama" in item for item in findings)


def test_installed_guard_dir_is_under_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))

    assert (
        doctor.installed_guard_dir()
        == tmp_path / ".gemini" / "config" / "plugins" / "multi-agents-guard"
    )


def test_missing_guard_source_omits_install_command(tmp_path, no_git, monkeypatch):
    config, _ = write_ai_company(tmp_path)
    _mock_healthy(monkeypatch)
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: tmp_path / "absent")
    monkeypatch.setattr(doctor, "GUARD_SOURCE", tmp_path / "no-source")

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "multi-agents-guard" in findings[0]
    assert "plugins/multi-agents-guard" in findings[0]
    assert "agy plugin install" not in findings[0]
