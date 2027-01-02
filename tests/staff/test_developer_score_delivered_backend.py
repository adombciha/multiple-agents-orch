"""A Developer task's score goes to the backend whose response was applied."""

import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, ollama_client, vendor_quota

FILE_BLOCKS = "[FILE_START: app.py]\nVALUE = 1\n[FILE_END: app.py]"


@pytest.fixture
def scored_app(implementation_app, monkeypatch):
    app = implementation_app
    app.config["ollama_router_enabled"] = False
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", Mock(return_value=["qwen3:8b"])
    )
    app.record_implementation_approval("approve")
    return app


def _staff_task_at(app, level, monkeypatch, routes):
    worker = f"rd-{level}-1"
    app.state["tasks"][0]["rd_level"] = level
    app.config["role_model_routes"][f"developer_{level}"] = routes
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([(worker, level)], {"T1": worker})),
    )


def test_completion_credits_ollama_staff_when_codex_route_hits_quota(
    scored_app, monkeypatch
):
    app = scored_app
    _staff_task_at(app, "senior", monkeypatch, [["codex", "auto"], ["ollama", "auto"]])
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(ollama_client, "call_ollama", Mock(return_value=FILE_BLOCKS))

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert "codex/offline" not in app.config.get("vendor_scores", {})
    assert app.config["worker_weights"]["rd"]["senior"] > 1.0


def test_completion_credits_the_vendor_that_delivered_for_an_ollama_level(
    scored_app, monkeypatch
):
    app = scored_app
    _staff_task_at(app, "junior", monkeypatch, [["ollama", "auto"], ["codex", "auto"]])
    monkeypatch.setattr(
        ollama_client, "call_ollama", Mock(side_effect=RuntimeError("model crashed"))
    )
    monkeypatch.setattr(backends, "call_codex", Mock(return_value=FILE_BLOCKS))
    before = app.config["worker_weights"]["rd"]["junior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert app.config["vendor_scores"]["codex/offline"]["jobs"] == 1
    assert app.config["worker_weights"]["rd"]["junior"] == before


def test_completion_without_a_recorded_call_uses_configured_backend(
    scored_app, monkeypatch
):
    app = scored_app
    monkeypatch.setattr(app, "call_agent", Mock(return_value=FILE_BLOCKS))

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert app.config["vendor_scores"]["codex/offline"]["jobs"] == 1


def test_delivered_backend_is_recorded_only_on_success(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(backends, "call_codex", Mock(return_value="ok"))
    monkeypatch.setattr(
        ollama_client, "call_ollama", Mock(side_effect=RuntimeError("model crashed"))
    )

    app.call_codex("prompt", role="developer_senior", model="offline")
    assert app.delivered_backend("developer_senior", "x") == "codex"

    with pytest.raises(RuntimeError, match="model crashed"):
        app.call_ollama("prompt", role="developer_senior", model="offline")
    assert app.delivered_backend("developer_senior", "x") == "codex"
    assert app.delivered_backend("developer_junior", "x") == "x"


def test_completion_credits_agy_when_codex_is_in_quota_cooldown(
    scored_app, monkeypatch
):
    app = scored_app
    _staff_task_at(app, "senior", monkeypatch, [["codex", "auto"], ["agy", "auto"]])
    vendor_quota.mark_backend_quota_exhausted(app, "codex")
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=AssertionError("codex should be skipped during cooldown")),
    )
    monkeypatch.setattr(backends, "call_agy", Mock(return_value=FILE_BLOCKS))
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert app.config["vendor_scores"]["agy/offline"]["jobs"] == 1
    assert "codex/offline" not in app.config.get("vendor_scores", {})
    assert app.config["worker_weights"]["rd"]["senior"] == before


def test_legacy_codex_quota_fallback_credits_agy(scored_app, monkeypatch):
    app = scored_app
    app.config["backends"]["developer_senior"] = "codex"
    _staff_task_at(app, "senior", monkeypatch, [["codex", "auto"], ["agy", "auto"]])
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(backends, "call_agy", Mock(return_value=FILE_BLOCKS))
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert app.config["vendor_scores"]["agy/offline"]["jobs"] == 1
    assert "codex/offline" not in app.config.get("vendor_scores", {})
    assert app.config["worker_weights"]["rd"]["senior"] == before


def test_legacy_codex_and_agy_fallback_credits_ollama_staff(scored_app, monkeypatch):
    app = scored_app
    app.config["backends"]["developer_senior"] = "codex"
    _staff_task_at(
        app,
        "senior",
        monkeypatch,
        [["codex", "auto"], ["agy", "auto"], ["ollama", "auto"]],
    )
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(
        backends, "call_agy", Mock(side_effect=RuntimeError("agy unavailable"))
    )
    monkeypatch.setattr(ollama_client, "call_ollama", Mock(return_value=FILE_BLOCKS))
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert "codex/offline" not in app.config.get("vendor_scores", {})
    assert "agy/offline" not in app.config.get("vendor_scores", {})
    assert app.config["worker_weights"]["rd"]["senior"] > before


def test_contract_rejected_first_route_credits_delivering_fallback(
    scored_app, monkeypatch
):
    app = scored_app
    _staff_task_at(app, "senior", monkeypatch, [["codex", "auto"], ["ollama", "auto"]])
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(return_value="Here is a prose summary without file blocks."),
    )
    monkeypatch.setattr(ollama_client, "call_ollama", Mock(return_value=FILE_BLOCKS))
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert "codex/offline" not in app.config.get("vendor_scores", {})
    assert app.config["worker_weights"]["rd"]["senior"] > before


def test_sequential_tasks_on_same_role_credit_each_tasks_delivering_backend(
    scored_app, monkeypatch
):
    app = scored_app
    app.state["tasks"].append(
        {
            "id": "T2",
            "description": "Implement helper.py",
            "status": "pending",
            "target_files": ["helper.py"],
            "rd_level": "senior",
            "qa_level": "senior",
        }
    )
    app.record_implementation_approval("approve")
    app.config["role_model_routes"]["developer_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(
            return_value=(
                [("rd-senior-1", "senior")],
                {"T1": "rd-senior-1", "T2": "rd-senior-1"},
            )
        ),
    )
    helper_blocks = "[FILE_START: helper.py]\nHELPER = 2\n[FILE_END: helper.py]"
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=[RuntimeError("transient timeout"), helper_blocks]),
    )
    monkeypatch.setattr(ollama_client, "call_ollama", Mock(return_value=FILE_BLOCKS))
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert app.config["worker_weights"]["rd"]["senior"] > before
    assert app.config["vendor_scores"]["codex/offline"]["jobs"] == 1


def test_other_role_delivery_does_not_leak_and_delivery_is_not_persisted_in_state(
    scored_app, monkeypatch
):
    app = scored_app
    monkeypatch.setattr(ollama_client, "call_ollama", Mock(return_value="ok"))
    app.call_ollama("prompt", role="qa_senior", model="qwen3:8b")
    monkeypatch.setattr(app, "call_agent", Mock(return_value=FILE_BLOCKS))

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert app.config["vendor_scores"]["codex/offline"]["jobs"] == 1
    persisted_state = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert "_delivered_backends" not in persisted_state
    persisted_config = json.loads(app.config_path.read_text(encoding="utf-8"))
    assert persisted_config["vendor_scores"]["codex/offline"]["jobs"] == 1


def test_revised_task_does_not_score_even_after_backend_fallback(
    scored_app, monkeypatch
):
    app = scored_app
    app.state["tasks"][0]["revisions"] = 1
    _staff_task_at(app, "senior", monkeypatch, [["codex", "auto"], ["ollama", "auto"]])
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(ollama_client, "call_ollama", Mock(return_value=FILE_BLOCKS))
    before = app.config["worker_weights"]["rd"]["senior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert "codex/offline" not in app.config.get("vendor_scores", {})
    assert app.config["worker_weights"]["rd"]["senior"] == before


def test_promoted_task_credits_delivered_backend_at_promoted_level(
    scored_app, monkeypatch
):
    app = scored_app
    app.state["tasks"][0]["rd_level"] = "junior"
    app.state["task_developer_promotions"] = {
        "T1": {"developer_junior": "developer_senior"}
    }
    app.config["role_model_routes"]["developer_senior"] = [
        ["codex", "auto"],
        ["ollama", "auto"],
    ]
    monkeypatch.setattr(
        app,
        "allocate_workers",
        Mock(return_value=([("rd-junior-1", "junior")], {"T1": "rd-junior-1"})),
    )
    monkeypatch.setattr(
        backends,
        "call_codex",
        Mock(side_effect=RuntimeError("429 Too Many Requests")),
    )
    monkeypatch.setattr(ollama_client, "call_ollama", Mock(return_value=FILE_BLOCKS))
    before_senior = app.config["worker_weights"]["rd"]["senior"]
    before_junior = app.config["worker_weights"]["rd"]["junior"]

    app.step_implementing()

    assert app.state["state"] == "TESTING"
    assert "codex/offline" not in app.config.get("vendor_scores", {})
    assert app.config["worker_weights"]["rd"]["senior"] > before_senior
    assert app.config["worker_weights"]["rd"]["junior"] == before_junior
    persisted_state = json.loads(app.state_path.read_text(encoding="utf-8"))
    assert "_delivered_backends" not in persisted_state
    persisted_config = json.loads(app.config_path.read_text(encoding="utf-8"))
    assert persisted_config["worker_weights"]["rd"]["senior"] > before_senior
