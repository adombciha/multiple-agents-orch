"""The Developer delivery record survives a pause and a resume in a new process."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from orchestrator import AgentOrchestrator
from orchestrator.core import backends
from orchestrator.main import clear_run_state, new_run_state
from test_rd_penalty_delivered_backend import (
    ROLE,
    _codex_failures,
    _deliver,
    _fail,
    _fail_in_qa,
    _reject_in_review,
    _vendor_first_app,
)


def _resume(app, monkeypatch):
    """What `continue`/`step` does: a new orchestrator that only has the disk state."""
    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    return _vendor_first_app(resumed, monkeypatch)


def _persisted_state(app):
    return json.loads(app.state_path.read_text(encoding="utf-8"))


def _paused_after_ollama_delivery(app, monkeypatch):
    _vendor_first_app(app, monkeypatch)
    _deliver(app, "ollama")
    app.save_state()
    return _resume(app, monkeypatch)


def test_qa_failure_after_reload_penalizes_backend_that_delivered(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_ollama_delivery(initialized_orchestrator, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    _fail_in_qa(app, monkeypatch)

    assert _codex_failures(app) == 0
    assert app.config["worker_weights"]["rd"]["senior"] < before
    assert "delivered_backends" in _persisted_state(app)


def test_reviewer_rejection_after_reload_penalizes_backend_that_delivered(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_ollama_delivery(initialized_orchestrator, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    _reject_in_review(app, monkeypatch)

    assert _codex_failures(app) == 0
    assert app.config["worker_weights"]["rd"]["senior"] < before


def test_old_state_without_delivery_record_falls_back_to_configured_backend(
    initialized_orchestrator, monkeypatch
):
    initialized_orchestrator.save_state()
    assert "delivered_backends" not in _persisted_state(initialized_orchestrator)
    app = _resume(initialized_orchestrator, monkeypatch)

    _fail_in_qa(app, monkeypatch)

    assert _codex_failures(app) > 0


def test_malformed_delivery_record_falls_back_to_default(initialized_orchestrator):
    app = initialized_orchestrator
    app.state["delivered_backends"] = {ROLE: "ollama"}

    assert app.delivered_backend(ROLE, "codex") == "codex"


def test_reset_clears_delivery_record(initialized_orchestrator):
    app = initialized_orchestrator
    _deliver(app, "ollama")

    clear_run_state(app, "PLANNING", reason="reset")

    assert "delivered_backends" not in app.state
    assert app.delivered_backend(ROLE, "codex") == "codex"


def test_new_run_state_has_no_delivery_record(initialized_orchestrator):
    app = initialized_orchestrator
    _deliver(app, "ollama")

    app.state = new_run_state()

    assert app.delivered_backend(ROLE, "codex") == "codex"


def test_failed_call_clears_persisted_record(initialized_orchestrator, monkeypatch):
    app = initialized_orchestrator
    _deliver(app, "ollama")
    app.save_state()
    assert ROLE in _persisted_state(app)["delivered_backends"]

    _fail(app, monkeypatch)
    app.save_state()

    assert ROLE not in _persisted_state(app)["delivered_backends"]


def test_escalation_after_reload_penalizes_backend_that_delivered(
    initialized_orchestrator, monkeypatch
):
    app = _paused_after_ollama_delivery(initialized_orchestrator, monkeypatch)
    before = app.config["worker_weights"]["rd"]["senior"]

    app.escalate_developer_backend()

    assert _codex_failures(app) == 0
    assert app.config["worker_weights"]["rd"]["senior"] < before


def test_end_to_end_implementing_persists_delivery_and_qa_after_reload_penalizes_delivering_backend(
    implementation_app, monkeypatch
):
    app = implementation_app
    app.state["run_id"] = "run-e2e"
    monkeypatch.setattr("orchestrator.roles.developer.brain.inject_prompt", Mock())
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"][ROLE] = [["codex", "auto"], ["ollama", "auto"]]
    monkeypatch.setattr(
        backends, "ollama_auto_candidates", Mock(return_value=["qwen3:8b"])
    )
    app.record_implementation_approval("approve")
    app.state["tasks"][0]["rd_level"] = "senior"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("rd-senior-1", "senior")], {"T1": "rd-senior-1"})),
    )
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(
        backends,
        "call_ollama",
        Mock(return_value="[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"),
    )

    app.step_implementing()

    persisted = _persisted_state(app)
    assert persisted["delivered_backends"][ROLE] == [app.state["run_id"], "ollama"]
    after_impl = app.config["worker_weights"]["rd"]["senior"]

    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    resumed.config["role_model_routes"][ROLE] = [["codex", "auto"], ["ollama", "auto"]]
    lookup = Mock(side_effect=AssertionError("vendor lookup must not run for ollama"))
    monkeypatch.setattr(resumed, "get_active_model_for_role", lookup)

    _fail_in_qa(resumed, monkeypatch)

    lookup.assert_not_called()
    assert _codex_failures(resumed) == 0
    assert resumed.config["worker_weights"]["rd"]["senior"] < after_impl


def test_persisted_record_from_another_run_id_is_ignored_after_reload(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    _deliver(app, "ollama")
    app.save_state()

    persisted = _persisted_state(app)
    persisted["run_id"] = "different-run-id"
    app.state_path.write_text(json.dumps(persisted, indent=2), encoding="utf-8")

    resumed = _resume(app, monkeypatch)
    before = resumed.config["worker_weights"]["rd"]["senior"]

    assert resumed.delivered_backend(ROLE, "codex") == "codex"
    _fail_in_qa(resumed, monkeypatch)

    assert _codex_failures(resumed) > 0
    assert resumed.config["worker_weights"]["rd"]["senior"] == before


@pytest.mark.parametrize(
    "bad_record",
    [
        None,
        [],
        ["only-one"],
        ["run-1", "ollama", "extra"],
        {"run_id": "x", "backend": "ollama"},
    ],
)
def test_malformed_delivery_records_fall_back_to_default_after_reload(
    initialized_orchestrator, bad_record
):
    app = initialized_orchestrator
    app.state["delivered_backends"] = {ROLE: bad_record}
    app.save_state()

    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()

    assert resumed.delivered_backend(ROLE, "codex") == "codex"


@pytest.mark.parametrize("empty_backend", ["", None])
def test_empty_backend_in_persisted_record_falls_back_to_default(
    initialized_orchestrator, empty_backend
):
    app = initialized_orchestrator
    app.state["delivered_backends"] = {ROLE: [app.state.get("run_id"), empty_backend]}
    app.save_state()

    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()

    assert resumed.delivered_backend(ROLE, "codex") == "codex"


def test_ollama_configured_vendor_delivery_after_reload_penalizes_delivering_vendor(
    initialized_orchestrator, monkeypatch
):
    app = _vendor_first_app(initialized_orchestrator, monkeypatch)
    app.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    app.state["last_developer_role"] = "developer_junior"
    app.state["tasks"][0]["rd_level"] = "junior"
    _deliver(app, "codex", role="developer_junior")
    app.save_state()

    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()
    resumed.config["role_model_routes"]["developer_junior"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    monkeypatch.setattr(
        resumed, "get_active_model_for_role", Mock(return_value="offline")
    )
    before = resumed.config["worker_weights"]["rd"]["junior"]

    _fail_in_qa(resumed, monkeypatch)

    assert resumed.config["vendor_scores"]["codex/offline"]["failures"] == 2
    assert resumed.config["worker_weights"]["rd"]["junior"] == before


def test_failed_call_clears_only_that_roles_persisted_record(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    _deliver(app, "ollama", role=ROLE)
    _deliver(app, "ollama", role="developer_junior")
    app.save_state()

    _fail(app, monkeypatch)
    app.save_state()

    resumed = AgentOrchestrator(app.workspace)
    resumed.load_config_and_state()

    assert resumed.delivered_backend(ROLE, "codex") == "codex"
    assert resumed.delivered_backend("developer_junior", "codex") == "ollama"
