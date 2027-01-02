"""Edge and error cases for cloud Architect/Reviewer fallback marking (#84, #66)."""

from __future__ import annotations

import json
import time
from unittest.mock import Mock

import pytest

from orchestrator.backends.cloud_routing import ModelDiscoveryError
from orchestrator.backends.vendor_quota import (
    backend_available as real_backend_available,
)
from orchestrator.core.errors import ResponseContractError
from tests.backends.test_local_review_refusal import (
    REVIEWS,
    _app,
    _cool_down,
    _models,
    _persist,
)
from tests.roles.test_review_verdict_source import APPROVED


def test_cloud_only_routes_keep_plain_runtime_and_discovery_errors(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [["codex", "auto"]]
    _, ollama = _models(monkeypatch)

    with pytest.raises(RuntimeError) as exc_info:
        app.call_agent("reviewer", "Review.")
    assert type(exc_info.value) is RuntimeError
    assert "All configured routes failed for reviewer" in str(exc_info.value)
    ollama.assert_not_called()

    app.state["failed_model_routes"] = []
    discovery = ModelDiscoveryError("codex", "unavailable", "catalog empty")
    _models(monkeypatch, codex=Mock(side_effect=discovery))

    with pytest.raises(ModelDiscoveryError) as disc_info:
        app.call_agent("reviewer", "Review.")
    assert disc_info.value.__cause__ is discovery


def test_discovery_error_falls_back_to_ollama_when_ollama_route_is_configured(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    discovery = ModelDiscoveryError("codex", "unavailable", "catalog empty")
    _, ollama = _models(monkeypatch, codex=Mock(side_effect=discovery))
    _persist(app)

    assert app.step() is True

    ollama.assert_called_once()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["review_verdicts"]["reviewer"]["backend"] == "ollama"
    assert app.state["review_verdicts"]["reviewer"]["fallback"] is True


def test_review_routes_rank_only_cloud_backends_and_do_not_mutate_config(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    original_routes = [["codex", "auto"], ["agy", "agy-x"], ["ollama", "auto"]]
    app.config["role_model_routes"]["reviewer"] = [list(r) for r in original_routes]
    app.config["ollama_router_enabled"] = True

    codex, ollama = _models(monkeypatch)
    agy = Mock(return_value=json.dumps(APPROVED))
    monkeypatch.setattr("orchestrator.backends.backends.call_agy", agy)
    seen_candidates: list[list[str]] = []

    def fake_router(_orch, _role, candidates, *_args, **_kwargs):
        seen_candidates.append(list(candidates))
        if "agy" in candidates and "codex" in candidates:
            return ["agy", "codex"]
        return list(candidates)

    monkeypatch.setattr(
        "orchestrator.backends.model_router.route_ollama_model_with_router", fake_router
    )
    _persist(app)

    app.step()

    assert ["codex", "agy"] in seen_candidates
    assert all("ollama" not in c or c == ["gemma4:e2b"] for c in seen_candidates)
    agy.assert_called_once()
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.config["role_model_routes"]["reviewer"] == original_routes


def test_cooldown_skips_cloud_and_falls_back_to_ollama_even_with_malformed_entries(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["agy", "agy-x"],
        ["ollama", "auto"],
    ]
    _, ollama = _models(monkeypatch)
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_agy",
        Mock(side_effect=RuntimeError("agy crashed")),
    )
    now = time.time()
    app.state["quota_exhausted_backends"] = {
        "codex": now + 300,
        "agy": now + 600,
        "expired_cloud": now - 60,
        "bool_cloud": True,
        "bad_cloud": "later",
    }
    monkeypatch.setattr(
        "orchestrator.backends.vendor_quota.backend_available", real_backend_available
    )
    _persist(app)

    assert app.step() is True

    ollama.assert_called_once()
    verdict = app.state["review_verdicts"]["reviewer"]
    assert verdict["backend"] == "ollama"
    assert verdict["fallback"] is True
    assert verdict["route_index"] == 2
    assert verdict["attempts"] == 1


def test_fresh_quota_failure_records_cooldown_and_falls_back_to_ollama(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    _, ollama = _models(
        monkeypatch, codex=Mock(side_effect=RuntimeError("usage limit reached"))
    )
    _persist(app)

    assert app.step() is True

    ollama.assert_called_once()
    assert app.state["quota_exhausted_backends"]["codex"] > time.time()
    assert app.state["review_verdicts"]["reviewer"]["backend"] == "ollama"
    assert app.state["review_verdicts"]["reviewer"]["fallback"] is True


def test_strict_json_contract_failure_stays_unchanged_with_and_without_routes(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    _, ollama = _models(monkeypatch, codex=Mock(return_value="not valid json"))

    with pytest.raises(
        ResponseContractError, match="Strict JSON contract failed for reviewer"
    ):
        app.step_reviewing_code()
    ollama.assert_not_called()

    no_routes_dir = tmp_path / "no_routes"
    no_routes_dir.mkdir()
    app2 = _app(no_routes_dir, monkeypatch)
    app2.config["role_model_routes"]["reviewer"] = []
    app2.config["backends"]["reviewer"] = "agy"
    _, ollama2 = _models(monkeypatch)
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_agy",
        Mock(side_effect=ResponseContractError("empty final response")),
    )

    with pytest.raises(
        ResponseContractError, match="Strict JSON contract failed for reviewer"
    ):
        app2.step_reviewing_code()
    ollama2.assert_not_called()


@pytest.mark.parametrize("backend", ["codex", "agy"])
def test_architect_cloud_failure_falls_back_to_ollama_in_reviewing_plan(
    tmp_path, monkeypatch, backend
):
    app = _app(tmp_path, monkeypatch, "REVIEWING_PLAN", "architect")
    model = "auto" if backend == "codex" else "agy-x"
    app.config["role_model_routes"]["architect"] = [
        [backend, model],
        ["ollama", "auto"],
    ]
    app.config["backends"]["architect"] = backend
    _, ollama = _models(monkeypatch, verdict={"status": "APPROVED", "feedback": []})
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_agy",
        Mock(side_effect=RuntimeError("agy crashed")),
    )
    _persist(app)

    assert app.step() is True

    ollama.assert_called_once()
    verdict = app.state["review_verdicts"]["architect"]
    assert verdict["backend"] == "ollama"
    assert verdict["fallback"] is True
    assert verdict["configured_route"] == f"{backend}/{model}"


def test_without_routes_ollama_backend_still_reviews_and_codex_quota_uses_agy(
    tmp_path, monkeypatch
):
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    local_app = _app(local_dir, monkeypatch)
    local_app.config["role_model_routes"]["reviewer"] = []
    local_app.config["backends"]["reviewer"] = "ollama"
    codex, ollama = _models(monkeypatch)
    _persist(local_app)

    local_app.step()

    ollama.assert_called_once()
    codex.assert_not_called()
    assert local_app.state["state"] == "WAITING_FOR_DELIVERY"
    assert local_app.state["review_verdicts"]["reviewer"]["fallback"] is False

    cloud_dir = tmp_path / "cloud"
    cloud_dir.mkdir()
    cloud_app = _app(cloud_dir, monkeypatch)
    cloud_app.config["role_model_routes"]["reviewer"] = [
        ["codex", "auto"],
        ["agy", "agy-x"],
        ["ollama", "auto"],
    ]
    cloud_app.config["backends"]["reviewer"] = "codex"
    _, ollama2 = _models(monkeypatch)
    agy = Mock(return_value=json.dumps(APPROVED))
    monkeypatch.setattr("orchestrator.backends.backends.call_agy", agy)
    _cool_down(cloud_app, monkeypatch, "codex")
    _persist(cloud_app)

    cloud_app.step()

    agy.assert_called_once()
    ollama2.assert_not_called()
    assert cloud_app.state["state"] == "WAITING_FOR_DELIVERY"
    assert cloud_app.state["review_verdicts"]["reviewer"]["fallback"] is True


@pytest.mark.parametrize("role, state", REVIEWS)
def test_run_to_end_completes_review_stage_via_local_fallback_with_warning_record(
    tmp_path, monkeypatch, role, state
):
    verdict_payload = (
        APPROVED if role == "reviewer" else {"status": "APPROVED", "feedback": []}
    )
    app = _app(tmp_path, monkeypatch, state, role)
    _, ollama = _models(monkeypatch, verdict=verdict_payload)
    _persist(app)

    app.step()

    ollama.assert_called_once()
    verdict = app.state["review_verdicts"][role]
    assert verdict["backend"] == "ollama"
    assert verdict["fallback"] is True
    assert verdict["route_index"] == 1
    assert verdict["attempts"] == 2


def test_ollama_first_route_falls_through_to_cloud_and_raises_plain_runtime_if_all_fail(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    app.config["role_model_routes"]["reviewer"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    codex = Mock(return_value=json.dumps(APPROVED))
    ollama = Mock(side_effect=RuntimeError("ollama crashed"))
    monkeypatch.setattr("orchestrator.backends.backends.call_codex", codex)
    monkeypatch.setattr("orchestrator.backends.ollama_client.call_ollama", ollama)
    _persist(app)

    app.step()

    ollama.assert_called_once()
    codex.assert_called_once()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.state["review_verdicts"]["reviewer"]["fallback"] is True
    assert app.state["review_verdicts"]["reviewer"]["route_index"] == 1

    all_fail_dir = tmp_path / "all_fail"
    all_fail_dir.mkdir()
    app2 = _app(all_fail_dir, monkeypatch)
    app2.config["role_model_routes"]["reviewer"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_codex",
        Mock(side_effect=RuntimeError("codex crashed")),
    )
    monkeypatch.setattr("orchestrator.backends.ollama_client.call_ollama", ollama)

    with pytest.raises(RuntimeError) as exc_info:
        app2.call_agent("reviewer", "Review.")
    assert type(exc_info.value) is RuntimeError
