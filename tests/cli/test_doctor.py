"""Offline tests for `python3 orchestrator.py doctor` (refs #187)."""

import copy
import sys

import pytest
import requests

from orchestrator.backends import ollama_endpoint
from orchestrator.cli import main as orchestrator_main
from orchestrator.core import doctor
from orchestrator.core.config import DEFAULT_CONFIG
from tests.helpers.ai_company import write_ai_company

ALL_DEFAULT_OLLAMA_MODELS = [
    "gemma4:latest",
    "qwen3.8:latest",
    "deepseek-r1:7b",
    "ornith:9b",
    "qwen3.5:9b",
    "granite4.2:8b",
    "d3:4b",
]


class FakeResponse:

    def __init__(self, status_code=200, payload=None, json_error=None):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error
        self.closed = False

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload

    def close(self):
        self.closed = True


def tags_response(models, status_code=200):
    return FakeResponse(
        status_code=status_code,
        payload={"models": [{"name": name} for name in models]},
    )


def run_doctor_cli(workspace, monkeypatch, capsys):
    monkeypatch.chdir(workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "doctor"])
    code = orchestrator_main.main() or 0
    return code, capsys.readouterr().out


def _mock_healthy(monkeypatch, models=ALL_DEFAULT_OLLAMA_MODELS):
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        doctor.requests,
        "get",
        lambda url, **kwargs: tags_response(models),
    )


def test_healthy_environment_reports_nothing(tmp_path, no_git, monkeypatch, capsys):
    config, _ = write_ai_company(tmp_path)
    _mock_healthy(monkeypatch)

    assert doctor.check(config) == []

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)
    assert code == 0
    assert "No problems found" in out


def test_missing_cli_is_reported_with_its_roles(tmp_path, no_git, monkeypatch, capsys):
    config, _ = write_ai_company(tmp_path)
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
    assert "agy" in findings[0]
    assert "reviewer" in findings[0]
    assert "codex" not in findings[0]
    assert "set-backend" not in findings[0]

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)
    assert code == 1
    assert "agy" in out


def test_uninstalled_ollama_model_is_reported(tmp_path, no_git, monkeypatch):
    config, _ = write_ai_company(tmp_path)
    installed = [m for m in ALL_DEFAULT_OLLAMA_MODELS if m != "qwen3.8:latest"]
    _mock_healthy(monkeypatch, models=installed)

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "qwen3.8:latest" in findings[0]
    assert "not installed" in findings[0]
    assert all("auto:" not in f and "gemini" not in f.lower() for f in findings)


def test_model_name_matching_follows_runtime(tmp_path, no_git, monkeypatch):
    config, _ = write_ai_company(tmp_path)
    installed = [
        "gemma4" if m == "gemma4:latest" else m for m in ALL_DEFAULT_OLLAMA_MODELS
    ]
    _mock_healthy(monkeypatch, models=installed)

    assert doctor.check(config) == []


def test_unreachable_ollama_is_one_finding_not_every_model_missing(
    tmp_path, no_git, monkeypatch, capsys
):
    config, _ = write_ai_company(tmp_path)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")

    def fail_get(url, **kwargs):
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(doctor.requests, "get", fail_get)

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "cannot reach ollama" in findings[0].lower()
    assert "not checked" in findings[0].lower()
    assert "not installed" not in findings[0].lower()

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)
    assert code == 1
    assert "not checked" in out.lower()


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda: FakeResponse(status_code=200, payload={"models": "x"}),
        lambda: FakeResponse(status_code=500, payload={"error": "boom"}),
        lambda: FakeResponse(status_code=200, json_error=ValueError("bad json")),
        lambda: FakeResponse(status_code=200, payload={"models": [{"name": 123}]}),
    ],
    ids=["non-list-models", "http-500", "invalid-json", "non-string-name"],
)
def test_malformed_tags_reply_is_reported_as_unreadable(
    tmp_path, no_git, monkeypatch, response_factory
):
    config, _ = write_ai_company(tmp_path)
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    responses = []

    def fake_get(url, **kwargs):
        resp = response_factory()
        responses.append(resp)
        return resp

    monkeypatch.setattr(doctor.requests, "get", fake_get)

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "cannot read" in findings[0].lower()
    assert "not checked" in findings[0].lower()
    assert "not installed" not in findings[0].lower()
    assert responses and responses[0].closed


def test_gemini_router_model_is_not_checked_locally(tmp_path, no_git, monkeypatch):
    without_router = [m for m in ALL_DEFAULT_OLLAMA_MODELS if m != "d3:4b"]
    _mock_healthy(monkeypatch, models=without_router)

    gemini_config = copy.deepcopy(DEFAULT_CONFIG)
    gemini_config["ollama_url"] = "http://localhost:11434"
    gemini_config["router_backend"] = "gemini"
    assert doctor.check(gemini_config) == []

    disabled_config = copy.deepcopy(DEFAULT_CONFIG)
    disabled_config["ollama_url"] = "http://localhost:11434"
    disabled_config["ollama_router_enabled"] = False
    assert doctor.check(disabled_config) == []


def test_no_pinned_ollama_models_makes_no_request(tmp_path, no_git, monkeypatch):
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["ollama_url"] = "http://localhost:11434"
    config["ollama_router_enabled"] = False
    config["model_tiers"]["ollama"] = []
    config["role_model_tiers"] = {}
    config["role_models"] = {role: "auto" for role in config["role_models"]}
    config["role_model_routes"] = {
        role: [["codex", "auto"], ["ollama", "auto"]]
        for role in config["role_model_routes"]
    }
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")

    def unexpected_get(url, **kwargs):
        raise AssertionError(
            "HTTP should not be called when no Ollama models are pinned"
        )

    monkeypatch.setattr(doctor.requests, "get", unexpected_get)

    assert doctor.check(config) == []


def test_doctor_writes_nothing(tmp_path, no_git, monkeypatch, capsys):
    config, _ = write_ai_company(
        tmp_path,
        config_overrides={
            "role_model_routes": {
                "manager": [["claude", "claude-3-7-sonnet"], ["codex", "auto"]],
            }
        },
        state_overrides={
            "state": "COMPLETED",
            "delivery": {"delivered": False, "token": "abc"},
        },
    )
    ai_dir = tmp_path / ".ai-company"
    (ai_dir / "worktree").mkdir()

    config_path = ai_dir / "config.json"
    state_path = ai_dir / "state.json"
    config_before = config_path.read_bytes()
    state_before = state_path.read_bytes()
    entries_before = sorted(p.name for p in ai_dir.iterdir())

    _mock_healthy(monkeypatch)

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 0, out
    assert config_path.read_bytes() == config_before
    assert state_path.read_bytes() == state_before
    assert sorted(p.name for p in ai_dir.iterdir()) == entries_before


def test_doctor_without_project_exits_1(tmp_path, no_git, monkeypatch, capsys):
    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert (
        "Project not initialized. Please run 'python3 orchestrator.py init' first."
        in out
    )


def test_invalid_config_json_exits_1(tmp_path, no_git, monkeypatch, capsys):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    (ai_dir / "config.json").write_text("{not json", encoding="utf-8")

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert "Cannot read config.json:" in out
    assert "Traceback" not in out


def test_auto_ollama_url_unreachable_reports_one_finding(monkeypatch):
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["ollama_url"] = "auto"
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", lambda: None)

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "Cannot reach Ollama at auto:" in findings[0]
    assert "not checked" in findings[0]


def test_deduplicates_roles_and_models_and_skips_malformed_entries(monkeypatch):
    config = {
        "ollama_url": "http://localhost:11434",
        "ollama_router_enabled": False,
        "backends": {"reviewer": "agy", "bad_role": 123},
        "model_tiers": {"ollama": ["dup:7b", "dup:7b"]},
        "role_model_backends": {"qa_senior": "ollama"},
        "role_model_tiers": {"qa_senior": "not-a-list"},
        "role_models": {"qa_senior": "dup:7b"},
        "role_model_routes": {
            "reviewer": [
                ["agy", "auto:gemini-neon-medium"],
                "bad-entry",
                ["ollama", "dup:7b"],
            ],
            "broken": "not-a-list",
        },
    }
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        doctor.requests,
        "get",
        lambda url, **kwargs: tags_response([]),
    )

    findings = doctor.check(config)

    assert len(findings) == 2
    assert findings[0].count("reviewer") == 1
    assert "dup:7b" in findings[1]
