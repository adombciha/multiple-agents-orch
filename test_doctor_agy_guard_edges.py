"""Edge cases for the doctor multi-agents-guard agy plugin check."""

from __future__ import annotations

import pytest

from orchestrator.core import doctor


@pytest.fixture(autouse=True)
def guard_plugin_installed():
    """Override the conftest fixture so these tests control plugin lookup."""
    yield


def _agy_on_path(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: tmp_path / "absent")


def test_legacy_backends_map_agy_is_reported(tmp_path, monkeypatch):
    _agy_on_path(monkeypatch, tmp_path)
    config = {"ollama_router_enabled": False, "backends": {"qa": "agy"}}

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "multi-agents-guard" in findings[0]
    assert "qa" in findings[0]


def test_plugin_dir_without_hooks_json_is_reported(tmp_path, monkeypatch):
    _agy_on_path(monkeypatch, tmp_path)
    empty = tmp_path / "empty-plugin"
    empty.mkdir()
    monkeypatch.setattr(doctor, "installed_guard_dir", lambda: empty)
    config = {"ollama_router_enabled": False, "backends": {"qa": "agy"}}

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "multi-agents-guard" in findings[0]


def test_guard_finding_returned_when_no_ollama_models(tmp_path, monkeypatch):
    _agy_on_path(monkeypatch, tmp_path)
    config = {
        "ollama_router_enabled": False,
        "role_model_routes": {"reviewer": [["agy", "gemini-x"]]},
    }

    findings = doctor.check(config)

    assert any("multi-agents-guard" in item for item in findings)
