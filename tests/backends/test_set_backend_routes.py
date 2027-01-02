"""set-backend rewrites the role's model routes so the chosen backend is called."""

import json
import sys
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.backends import model_router, ollama_client, vendor_quota
from orchestrator.cli import main as orchestrator_main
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
        ollama_client, "ollama_auto_candidates", Mock(return_value=["gemma4:latest"])
    )
    # A router that would prefer codex whenever it is offered.
    monkeypatch.setattr(
        model_router,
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
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))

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


def _stub_call_backends(
    monkeypatch,
    app,
    *,
    agy_error=None,
    backend_available=True,
):
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", Mock(return_value=["gemma4:latest"])
    )
    monkeypatch.setattr(
        model_router,
        "route_ollama_model_with_router",
        lambda _app, _role, candidates, *a, **k: sorted(
            candidates, key=lambda c: c != "codex"
        ),
    )
    monkeypatch.setattr(
        vendor_quota, "backend_available", Mock(return_value=backend_available)
    )
    for name in ("save_state", "check_model_cancellation", "validate_routed_response"):
        monkeypatch.setattr(app, name, Mock(return_value=None))

    calls = []

    def recorder(backend, error=None):
        def call(*args, model=None, **kwargs):
            calls.append((backend, model))
            if error is not None:
                raise error
            return "ok"

        return call

    monkeypatch.setattr(app, "call_codex", recorder("codex"))
    monkeypatch.setattr(app, "call_agy", recorder("agy", agy_error))
    monkeypatch.setattr(app, "call_agent_ollama_fallback", recorder("ollama"))
    return calls


def test_set_backend_absent_route_roles_dispatch_through_call_agent(
    initialized_orchestrator, monkeypatch
):
    workspace = initialized_orchestrator.workspace
    _run(workspace, monkeypatch, "set-backend", "assistant", "agy")
    _run(workspace, monkeypatch, "set-backend", "qa", "codex")
    _run(workspace, monkeypatch, "set-backend", "sales", "codex")

    app = _load(workspace)
    assert _on_disk(app)["role_model_routes"]["assistant"] == [
        ["agy", DEFAULT_AGY_SELECTOR]
    ]
    calls = _stub_call_backends(monkeypatch, app)

    assert app.call_agent("assistant", "p", "s") == "ok"
    for role in QA_ROLES:
        assert app.call_agent(role, "p", "s") == "ok"
    assert app.call_agent("sales", "p", "s") == "ok"
    assert calls == [
        ("agy", DEFAULT_AGY_SELECTOR),
        ("codex", "auto"),
        ("codex", "auto"),
        ("codex", "auto"),
        ("codex", "auto"),
    ]


@pytest.mark.parametrize("backend_available", [True, False], ids=["error", "cooldown"])
def test_set_backend_drops_fallback_routes_when_chosen_backend_fails(
    initialized_orchestrator, monkeypatch, backend_available
):
    workspace = initialized_orchestrator.workspace
    _run(workspace, monkeypatch, "set-backend", "reviewer", "agy")
    app = _load(workspace)
    calls = _stub_call_backends(
        monkeypatch,
        app,
        agy_error=RuntimeError("agy unavailable"),
        backend_available=backend_available,
    )

    with pytest.raises(RuntimeError, match="All configured routes failed"):
        app.call_agent("reviewer", "p", "s")

    expected = [("agy", DEFAULT_AGY_SELECTOR)] if backend_available else []
    assert calls == expected


def test_set_backend_developer_ollama_routes_calls_and_blocks_vendor_hire(
    initialized_orchestrator, monkeypatch
):
    workspace = initialized_orchestrator.workspace
    _run(workspace, monkeypatch, "set-backend", "developer", "ollama")
    app = _load(workspace)
    calls = _stub_call_backends(monkeypatch, app)

    assert app.call_agent("developer_senior", "p", "s") == "ok"
    assert app.call_agent("developer_middle", "p", "s") == "ok"
    assert calls == [("ollama", "gemma4:latest"), ("ollama", "gemma4:latest")]
    assert app.maybe_hire_vendor({"id": "T1", "revisions": 2}) is None


def test_set_backend_keeps_multiple_pinned_routes_and_switches_back_cleanly(
    tmp_path, no_git, monkeypatch
):
    _project(
        tmp_path,
        {
            "backends": {"developer": "codex", "manager": "codex"},
            "role_model_routes": {
                "developer_senior": [
                    ["codex", "gpt-x"],
                    ["agy", "pin-1"],
                    ["agy", "pin-2"],
                    ["ollama", "auto"],
                ],
                "reviewer": [["codex", "pinned-rev"], ["ollama", "auto"]],
            },
            "custom_owner_key": "keep",
        },
    )

    _run(tmp_path, monkeypatch, "set-backend", "developer", "agy")

    disk = _on_disk(_load(tmp_path))
    assert disk == {
        "backends": {
            "developer": "codex",
            "manager": "codex",
            **dict.fromkeys(DEVELOPER_ROLES, "agy"),
        },
        "role_model_routes": {
            "developer_senior": [["agy", "pin-1"], ["agy", "pin-2"]],
            "developer_middle": [["agy", DEFAULT_AGY_SELECTOR]],
            "developer_junior": [["agy", DEFAULT_AGY_SELECTOR]],
            "reviewer": [["codex", "pinned-rev"], ["ollama", "auto"]],
        },
        "custom_owner_key": "keep",
    }

    _run(tmp_path, monkeypatch, "set-backend", "developer", "codex")

    switched = _on_disk(_load(tmp_path))
    for role in DEVELOPER_ROLES:
        assert switched["role_model_routes"][role] == [["codex", "auto"]]
    assert switched["role_model_routes"]["reviewer"] == [
        ["codex", "pinned-rev"],
        ["ollama", "auto"],
    ]


def test_set_backend_without_config_file_creates_minimal_config(
    tmp_path, no_git, monkeypatch
):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    (ai_dir / "state.json").write_text(
        json.dumps({"state": "PLANNING"}), encoding="utf-8"
    )

    _run(tmp_path, monkeypatch, "set-backend", "reviewer", "agy")

    assert json.loads((ai_dir / "config.json").read_text(encoding="utf-8")) == {
        "backends": {"reviewer": "agy"},
        "role_model_routes": {"reviewer": [["agy", DEFAULT_AGY_SELECTOR]]},
    }


def test_set_backend_missing_state_returns_1_and_keeps_config(
    tmp_path, no_git, monkeypatch, capsys
):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    raw = json.dumps({"backends": {"reviewer": "codex"}})
    (ai_dir / "config.json").write_text(raw, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "set-backend", "reviewer", "agy"]
    )

    assert orchestrator_main.main() == 1

    output = capsys.readouterr()
    combined = output.out + output.err
    assert "Project not initialized" in combined
    assert "Traceback" not in combined
    assert (ai_dir / "config.json").read_text(encoding="utf-8") == raw


def test_set_backend_corrupt_config_propagates_and_keeps_file(
    tmp_path, no_git, monkeypatch
):
    ai_dir = tmp_path / ".ai-company"
    ai_dir.mkdir()
    (ai_dir / "config.json").write_text("{corrupt", encoding="utf-8")
    (ai_dir / "state.json").write_text(
        json.dumps({"state": "PLANNING"}), encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["orchestrator.py", "set-backend", "reviewer", "agy"]
    )

    with pytest.raises(json.JSONDecodeError):
        orchestrator_main.main()

    assert (ai_dir / "config.json").read_text(encoding="utf-8") == "{corrupt"


@pytest.mark.parametrize(
    ("role", "backend"),
    [("unknown_role", "agy"), ("reviewer", "claude")],
    ids=["unknown-role", "unknown-backend"],
)
def test_set_backend_rejects_invalid_role_or_backend(
    initialized_orchestrator, monkeypatch, role, backend
):
    app = initialized_orchestrator
    before = app.config_path.read_bytes()
    monkeypatch.chdir(app.workspace)
    monkeypatch.setattr(sys, "argv", ["orchestrator.py", "set-backend", role, backend])

    with pytest.raises(SystemExit) as exc:
        orchestrator_main.main()

    assert exc.value.code == 2
    assert app.config_path.read_bytes() == before
