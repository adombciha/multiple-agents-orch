"""Caller-level checks for `doctor` that test_doctor.py does not cover (refs #187)."""

import copy
from contextlib import contextmanager
from unittest.mock import Mock

import pytest
import requests

import orchestrator
from orchestrator import AgentOrchestrator
from orchestrator.backends import ollama_endpoint
from orchestrator.core import doctor
from orchestrator.core.config import DEFAULT_CONFIG
from tests.cli.test_doctor import (
    ALL_DEFAULT_OLLAMA_MODELS,
    FakeResponse,
    run_doctor_cli,
    tags_response,
)
from tests.helpers.ai_company import write_ai_company

URL = "http://localhost:11434"


def _environment(monkeypatch, models=ALL_DEFAULT_OLLAMA_MODELS, missing=()):
    """Fake PATH and /api/tags; return the recorded (url, kwargs) GET calls."""
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return tags_response(models)

    monkeypatch.setattr(
        doctor.shutil,
        "which",
        lambda name: None if name in missing else f"/usr/bin/{name}",
    )
    monkeypatch.setattr(doctor.requests, "get", fake_get)
    return calls


def _bare_config(**overrides) -> dict:
    return {"ollama_url": URL, "ollama_router_enabled": False, **overrides}


def _snapshot(root) -> dict:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in root.rglob("*")
    }


def test_real_non_json_reply_is_unreadable_not_unreachable(monkeypatch):
    # What a wrong server on the port returns. A real Response raises
    # requests' JSONDecodeError, which is also a RequestException.
    reply = requests.Response()
    reply.status_code = 200
    reply._content = b"<html>not ollama</html>"
    _environment(monkeypatch)
    monkeypatch.setattr(doctor.requests, "get", lambda url, **kwargs: reply)

    findings = doctor.check(copy.deepcopy(DEFAULT_CONFIG) | {"ollama_url": URL})

    assert len(findings) == 1
    assert "cannot read" in findings[0].lower()
    assert "not checked" in findings[0].lower()


@pytest.mark.parametrize(
    "payload",
    [[], {}, {"models": ["gemma4:latest"]}],
    ids=["top-level-list", "no-models-key", "non-dict-item"],
)
def test_wrongly_shaped_tags_reply_never_means_everything_missing(monkeypatch, payload):
    _environment(monkeypatch)
    monkeypatch.setattr(
        doctor.requests, "get", lambda url, **kwargs: FakeResponse(payload=payload)
    )

    findings = doctor.check(_bare_config(model_tiers={"ollama": ["gemma4:latest"]}))

    assert len(findings) == 1
    assert "cannot read" in findings[0].lower()
    assert "not installed" not in findings[0]


def test_timeout_is_one_unreachable_finding(monkeypatch):
    _environment(monkeypatch)

    def time_out(url, **kwargs):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(doctor.requests, "get", time_out)

    findings = doctor.check(_bare_config(model_tiers={"ollama": ["a:1b", "b:1b"]}))

    assert len(findings) == 1
    assert "not checked" in findings[0]


@pytest.mark.parametrize(
    "source",
    [
        {"model_tiers": {"ollama": ["only:7b"]}},
        {
            "role_model_backends": {"qa_middle": "ollama"},
            "role_model_tiers": {"qa_middle": ["only:7b"]},
        },
        {
            "role_model_backends": {"devops": "ollama"},
            "role_models": {"devops": "only:7b"},
        },
        {"role_model_routes": {"manager": [["ollama", "only:7b"]]}},
        {"ollama_router_enabled": True, "ollama_router_model": "only:7b"},
    ],
    ids=["model-tiers", "role-tiers", "role-model", "pinned-route", "router"],
)
def test_each_configured_source_is_checked_on_its_own(monkeypatch, source):
    _environment(monkeypatch, models=[])

    findings = doctor.check(_bare_config(**source))

    assert len(findings) == 1
    assert "`only:7b`" in findings[0]
    assert "not installed" in findings[0]


def test_other_backends_models_are_not_looked_up_in_ollama(monkeypatch):
    calls = _environment(monkeypatch, models=[])
    config = _bare_config(
        role_model_backends={"reviewer": "codex"},
        role_models={"reviewer": "cloud-model"},
        role_model_tiers={"reviewer": ["cloud-tier"]},
        role_model_routes={"reviewer": [["codex", "cloud-route"]]},
        model_tiers={"codex": ["cloud-codex"], "ollama": ["auto:anything"]},
    )

    assert doctor.check(config) == []
    assert calls == []


def test_findings_are_ordered_one_line_each(tmp_path, no_git, monkeypatch, capsys):
    config, _ = write_ai_company(tmp_path)
    gone = {"qwen3.8:latest", "d3:4b"}
    installed = [m for m in ALL_DEFAULT_OLLAMA_MODELS if m not in gone]
    _environment(monkeypatch, models=installed, missing={"agy"})

    findings = doctor.check(config)

    assert len(findings) == 3
    assert "`agy`" in findings[0]
    assert "`d3:4b`" in findings[1]
    assert "`qwen3.8:latest`" in findings[2]
    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)
    assert code == 1
    assert [line[3:] for line in out.splitlines() if line.startswith(" - ")] == findings


def test_only_reads_tags_with_a_timeout_and_never_calls_a_model(
    tmp_path, no_git, monkeypatch, capsys
):
    write_ai_company(tmp_path)
    calls = _environment(monkeypatch)
    post = Mock(side_effect=AssertionError("doctor must not call a model"))
    monkeypatch.setattr(requests, "post", post)

    code, _ = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 0
    assert calls
    assert all(url == f"{URL}/api/tags" and kw["timeout"] for url, kw in calls)
    post.assert_not_called()
    # no_git mocks subprocess.run; only git may be spawned, never a backend CLI.
    spawned = orchestrator.subprocess.run.call_args_list
    assert all(call.args[0][0] == "git" for call in spawned)


def test_auto_url_resolves_to_the_gateway_and_checks_models(monkeypatch):
    _environment(monkeypatch)
    monkeypatch.setattr(ollama_endpoint, "get_windows_host_ip", lambda: "172.20.0.1")

    def fake_get(url, **kwargs):
        if not url.startswith("http://172.20.0.1:11434/"):
            raise requests.ConnectionError("refused")
        return tags_response([])

    monkeypatch.setattr(doctor.requests, "get", fake_get)
    config = _bare_config(ollama_url="auto", model_tiers={"ollama": ["only:7b"]})

    findings = doctor.check(config)

    assert len(findings) == 1
    assert "not installed" in findings[0]


def test_partial_config_gets_defaults_merged(tmp_path, no_git, monkeypatch, capsys):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    (ai_dir / "config.json").write_text(f'{{"ollama_url": "{URL}"}}', encoding="utf-8")
    _environment(monkeypatch, models=[])

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert "`gemma4:latest`" in out
    assert "`d3:4b`" in out


def test_legacy_backend_is_migrated_before_checking(
    tmp_path, no_git, monkeypatch, capsys
):
    write_ai_company(
        tmp_path,
        config_overrides={
            "backends": {"manager": "claude"},
            "role_model_routes": {"manager": [["claude", "claude-3-7-sonnet"]]},
        },
    )
    _environment(monkeypatch, missing={"claude", "grok"})

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 0, out


def test_config_that_is_not_an_object_exits_1(tmp_path, no_git, monkeypatch, capsys):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    (ai_dir / "config.json").write_text("[1, 2]", encoding="utf-8")

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert "Cannot read config.json" in out


def test_problem_run_writes_nothing_and_takes_no_lock(
    tmp_path, no_git, monkeypatch, capsys
):
    write_ai_company(tmp_path)
    _environment(monkeypatch, missing={"agy", "codex"})

    def unreachable(url, **kwargs):
        raise requests.ConnectionError("refused")

    @contextmanager
    def busy(self):
        raise RuntimeError("Workflow execution is already in progress.")
        yield

    monkeypatch.setattr(doctor.requests, "get", unreachable)
    monkeypatch.setattr(AgentOrchestrator, "execution_lock", busy)
    before = _snapshot(tmp_path)

    code, out = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert "not checked" in out
    assert _snapshot(tmp_path) == before


def test_uninitialized_directory_is_left_empty(tmp_path, no_git, monkeypatch, capsys):
    code, _ = run_doctor_cli(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert _snapshot(tmp_path) == {}
