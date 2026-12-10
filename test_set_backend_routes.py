"""set-backend rewrites the role's model routes so the chosen backend is called."""

import json
import sys
from unittest.mock import Mock

from orchestrator import AgentOrchestrator
from orchestrator import main as orchestrator_main
from orchestrator.core import backends
from orchestrator.core.config import DEFAULT_AGY_SELECTOR

QA_ROLES = ("qa_senior", "qa_middle", "qa_junior")
DEVELOPER_ROLES = ("developer_senior", "developer_middle", "developer_junior")


def _project(tmp_path, config):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    (ai_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (ai_dir / "state.json").write_text(
        json.dumps({"state": "PLANNING"}), encoding="utf-8"
    )


def _load(tmp_path):
    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    return app


def _on_disk(app):
    return json.loads(app.config_path.read_text(encoding="utf-8"))


def _run(tmp_path, monkeypatch, *argv):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", *argv])
    assert not orchestrator_main.main()


def test_set_backend_reviewer_agy_makes_reviewer_calls_use_agy(
    tmp_path, no_git, monkeypatch
):
    _project(tmp_path, {})
    _run(tmp_path, monkeypatch, "set-backend", "reviewer", "agy")
    app = _load(tmp_path)
    monkeypatch.setattr(
        backends, "ollama_auto_candidates", Mock(return_value=["gemma4:latest"])
    )
    # A router that would prefer codex whenever it is offered.
    monkeypatch.setattr(
        backends,
        "route_ollama_model_with_router",
        lambda app, role, candidates, *a, **k: sorted(
            candidates, key=lambda c: c != "codex"
        ),
    )
    calls = []

    def recorder(backend):
        def call(*args, model=None, **kwargs):
            calls.append((backend, model))
            return "ok"

        return call

    monkeypatch.setattr(app, "call_codex", recorder("codex"))
    monkeypatch.setattr(app, "call_agy", recorder("agy"))
    monkeypatch.setattr(app, "call_agent_ollama_fallback", recorder("ollama"))
    for name in ("save_state", "check_model_cancellation", "validate_routed_response"):
        monkeypatch.setattr(app, name, Mock(return_value=None))
    monkeypatch.setattr(backends, "backend_available", Mock(return_value=True))

    assert app.call_role_model_routes("reviewer", "p", "s") == "ok"
    assert calls == [("agy", DEFAULT_AGY_SELECTOR)]


def test_set_backend_qa_codex_routes_every_qa_level_to_codex(
    tmp_path, no_git, monkeypatch
):
    _project(tmp_path, {})

    _run(tmp_path, monkeypatch, "set-backend", "qa", "codex")

    app = _load(tmp_path)
    for role in QA_ROLES:
        assert _on_disk(app)["role_model_routes"][role] == [["codex", "auto"]]
        assert app.config["role_model_routes"][role] == [["codex", "auto"]]


def test_set_backend_keeps_pinned_model_and_other_roles(tmp_path, no_git, monkeypatch):
    _project(
        tmp_path,
        {
            "role_model_routes": {
                "ra": [["agy", "pinned-agy-model"], ["ollama", "auto"]]
            }
        },
    )

    _run(tmp_path, monkeypatch, "set-backend", "ra", "agy")

    app = _load(tmp_path)
    assert _on_disk(app)["role_model_routes"] == {"ra": [["agy", "pinned-agy-model"]]}


def test_set_backend_developer_ollama_drops_vendor_routes(
    tmp_path, no_git, monkeypatch
):
    _project(tmp_path, {})

    _run(tmp_path, monkeypatch, "set-backend", "developer", "ollama")

    disk = _on_disk(_load(tmp_path))
    for role in DEVELOPER_ROLES:
        assert disk["role_model_routes"][role] == [["ollama", "auto"]]
        assert disk["backends"][role] == "ollama"
