"""Edge and error cases for cloud Architect/Reviewer local fallback refusal (#199)."""

from __future__ import annotations

import json
import time
from unittest.mock import Mock

import pytest

from orchestrator.core.backends import backend_available as real_backend_available
from orchestrator.core.cloud_routing import ModelDiscoveryError
from orchestrator.core.errors import LocalReviewRefused, ResponseContractError
from test_local_review_refusal import (
    REVIEWS,
    _app,
    _assert_paused,
    _cool_down,
    _models,
    _persist,
)
from test_review_verdict_source import APPROVED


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


def test_discovery_error_refuses_local_fallback_when_ollama_route_was_configured(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    discovery = ModelDiscoveryError("codex", "unavailable", "catalog empty")
    _, ollama = _models(monkeypatch, codex=Mock(side_effect=discovery))
    _persist(app)

    assert app.step() is False

    ollama.assert_not_called()
    details = _assert_paused(app, "REVIEWING_CODE")
    assert "catalog empty" in details
    assert "python3 orchestrator.py set-backend reviewer ollama" in details


def test_review_routes_skip_ollama_discovery_exclude_router_and_do_not_mutate_config(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    original_routes = [["codex", "auto"], ["agy", "agy-x"], ["ollama", "auto"]]
    app.config["role_model_routes"]["reviewer"] = [list(r) for r in original_routes]
    app.config["ollama_router_enabled"] = True

    codex, ollama = _models(monkeypatch)
    agy = Mock(return_value=json.dumps(APPROVED))
    monkeypatch.setattr("orchestrator.core.backends.call_agy", agy)
    monkeypatch.setattr(
        "orchestrator.core.backends.ollama_auto_candidates",
        Mock(side_effect=AssertionError("Ollama discovery must be skipped")),
    )
    seen_candidates: list[list[str]] = []

    def fake_router(_orch, _role, candidates, *_args, **_kwargs):
        seen_candidates.append(list(candidates))
        return ["agy", "codex"]

    monkeypatch.setattr(
        "orchestrator.core.backends.route_ollama_model_with_router", fake_router
    )
    _persist(app)

    app.step()

    assert seen_candidates == [["codex", "agy"]]
    agy.assert_called_once()
    codex.assert_not_called()
    ollama.assert_not_called()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"
    assert app.config["role_model_routes"]["reviewer"] == original_routes


def test_cooldown_message_filters_ollama_expired_bool_and_non_numeric_entries(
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
        "orchestrator.core.backends.call_agy",
        Mock(side_effect=RuntimeError("agy crashed")),
    )
    now = time.time()
    codex_until = now + 300
    agy_until = now + 600
    app.state["quota_exhausted_backends"] = {
        "codex": codex_until,
        "agy": agy_until,
        "ollama": now + 900,
        "expired_cloud": now - 60,
        "bool_cloud": True,
        "bad_cloud": "later",
    }
    monkeypatch.setattr(
        "orchestrator.core.backends.backend_available", real_backend_available
    )
    _persist(app)

    assert app.step() is False

    ollama.assert_not_called()
    details = _assert_paused(app, "REVIEWING_CODE")
    codex_ends = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(codex_until))
    agy_ends = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(agy_until))
    assert f"codex is in quota cooldown until {codex_ends}" in details
    assert f"agy is in quota cooldown until {agy_ends}" in details
    assert "continuing earlier pauses again" in details
    assert "ollama is in quota cooldown" not in details
    assert "expired_cloud" not in details
    assert "bool_cloud" not in details
    assert "bad_cloud" not in details


def test_fresh_quota_failure_records_cooldown_and_names_it_immediately(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    _, ollama = _models(
        monkeypatch, codex=Mock(side_effect=RuntimeError("usage limit reached"))
    )
    _persist(app)

    assert app.step() is False

    ollama.assert_not_called()
    details = _assert_paused(app, "REVIEWING_CODE")
    recorded = app.state["quota_exhausted_backends"]["codex"]
    ends = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(recorded))
    assert f"codex is in quota cooldown until {ends}" in details


def test_strict_json_contract_failure_stays_unchanged_with_and_without_routes(
    tmp_path, monkeypatch
):
    app = _app(tmp_path, monkeypatch)
    _, ollama = _models(monkeypatch, codex=Mock(return_value="not valid json"))

    with pytest.raises(
        RuntimeError, match="Strict JSON contract failed for reviewer"
    ) as exc_info:
        app.step_reviewing_code()
    assert not isinstance(exc_info.value, LocalReviewRefused)
    ollama.assert_not_called()

    no_routes_dir = tmp_path / "no_routes"
    no_routes_dir.mkdir()
    app2 = _app(no_routes_dir, monkeypatch)
    app2.config["role_model_routes"]["reviewer"] = []
    app2.config["backends"]["reviewer"] = "agy"
    _, ollama2 = _models(monkeypatch)
    monkeypatch.setattr(
        "orchestrator.core.backends.call_agy",
        Mock(side_effect=ResponseContractError("empty final response")),
    )

    with pytest.raises(
        RuntimeError, match="Strict JSON contract failed for reviewer"
    ) as exc_info2:
        app2.step_reviewing_code()
    assert not isinstance(exc_info2.value, LocalReviewRefused)
    ollama2.assert_not_called()


@pytest.mark.parametrize("backend", ["codex", "agy"])
def test_architect_without_routes_pauses_in_reviewing_plan(
    tmp_path, monkeypatch, backend
):
    app = _app(tmp_path, monkeypatch, "REVIEWING_PLAN", "architect")
    model = "auto" if backend == "codex" else "agy-x"
    app.config["role_model_routes"]["architect"] = [
        [backend, model],
        ["ollama", "auto"],
    ]
    app.config["backends"]["architect"] = backend
    _, ollama = _models(monkeypatch)
    monkeypatch.setattr(
        "orchestrator.core.backends.call_agy",
        Mock(side_effect=RuntimeError("agy crashed")),
    )
    _persist(app)

    assert app.step() is False

    ollama.assert_not_called()
    details = _assert_paused(app, "REVIEWING_PLAN")
    assert f"first configured backend is {backend}" in details
    assert "python3 orchestrator.py set-backend architect ollama" in details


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
    monkeypatch.setattr("orchestrator.core.backends.call_agy", agy)
    _cool_down(cloud_app, monkeypatch, "codex")
    _persist(cloud_app)

    cloud_app.step()

    agy.assert_called_once()
    ollama2.assert_not_called()
    assert cloud_app.state["state"] == "WAITING_FOR_DELIVERY"


@pytest.mark.parametrize("role, state", REVIEWS)
def test_run_to_end_pauses_cleanly_and_writes_human_review_report(
    tmp_path, monkeypatch, role, state
):
    app = _app(tmp_path, monkeypatch, state, role)
    _, ollama = _models(monkeypatch)
    _persist(app)

    app.run_to_end()

    ollama.assert_not_called()
    details = _assert_paused(app, state)
    assert app.state["human_review_source"] == "Orchestrator"
    assert app.state["human_review_kind"] == "resume"
    report = app.human_report_path.read_text(encoding="utf-8")
    assert details in report
    assert f"python3 orchestrator.py set-backend {role} ollama" in report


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
    monkeypatch.setattr("orchestrator.core.backends.call_codex", codex)
    monkeypatch.setattr("orchestrator.core.backends.call_ollama", ollama)
    _persist(app)

    app.step()

    ollama.assert_called_once()
    codex.assert_called_once()
    assert app.state["state"] == "WAITING_FOR_DELIVERY"

    all_fail_dir = tmp_path / "all_fail"
    all_fail_dir.mkdir()
    app2 = _app(all_fail_dir, monkeypatch)
    app2.config["role_model_routes"]["reviewer"] = [
        ["ollama", "auto"],
        ["codex", "auto"],
    ]
    monkeypatch.setattr(
        "orchestrator.core.backends.call_codex",
        Mock(side_effect=RuntimeError("codex crashed")),
    )
    monkeypatch.setattr("orchestrator.core.backends.call_ollama", ollama)

    with pytest.raises(RuntimeError) as exc_info:
        app2.call_agent("reviewer", "Review.")
    assert type(exc_info.value) is RuntimeError
