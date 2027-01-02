"""AGY auto selector effort fallback when the router gives no usable ranking (issue #60)."""

from unittest.mock import Mock

from orchestrator.backends import backends, cloud_routing, model_router


def _fake_catalog(monkeypatch, efforts):
    available = {
        f"auto:gemini-neon-{effort}": f"gemini-4-neon-{effort}" for effort in efforts
    }

    def resolve(selector):
        if selector in available:
            return available[selector]
        raise cloud_routing.ModelDiscoveryError(
            "agy", "no_match", f"no model for {selector}"
        )

    monkeypatch.setattr(backends, "resolve_agy_model", resolve)


def test_unranked_neon_medium_selector_uses_medium(
    initialized_orchestrator, monkeypatch
):
    _fake_catalog(monkeypatch, ("low", "medium", "high"))
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )

    selected = cloud_routing.select_agy_model(
        initialized_orchestrator,
        "developer_senior",
        "implement task",
        "auto:gemini-neon-medium",
    )

    assert selected == "gemini-4-neon-medium"


def test_unranked_selector_ignores_router_output_outside_candidates(
    initialized_orchestrator, monkeypatch
):
    _fake_catalog(monkeypatch, ("low", "medium", "high"))
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=["bogus"])
    )

    selected = cloud_routing.select_agy_model(
        initialized_orchestrator,
        "developer_senior",
        "implement task",
        "auto:gemini-neon-medium",
    )

    assert selected == "gemini-4-neon-medium"


def test_unranked_selector_falls_back_to_nearest_lower_effort(
    initialized_orchestrator, monkeypatch
):
    _fake_catalog(monkeypatch, ("low", "high"))
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )

    selected = cloud_routing.select_agy_model(
        initialized_orchestrator,
        "developer_senior",
        "implement task",
        "auto:gemini-neon-medium",
    )

    assert selected == "gemini-4-neon-low"


def test_unranked_low_selector_without_low_uses_nearest_higher(
    initialized_orchestrator, monkeypatch
):
    _fake_catalog(monkeypatch, ("medium", "high"))
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )

    selected = cloud_routing.select_agy_model(
        initialized_orchestrator,
        "developer_senior",
        "implement task",
        "auto:gemini-neon-low",
    )

    assert selected == "gemini-4-neon-medium"


def test_unranked_high_selector_uses_high(initialized_orchestrator, monkeypatch):
    _fake_catalog(monkeypatch, ("low", "medium", "high"))
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )

    selected = cloud_routing.select_agy_model(
        initialized_orchestrator,
        "developer_senior",
        "implement task",
        "auto:gemini-neon-high",
    )

    assert selected == "gemini-4-neon-high"


def test_router_ranking_still_wins(initialized_orchestrator, monkeypatch):
    _fake_catalog(monkeypatch, ("low", "medium", "high"))
    rank = Mock(
        return_value=[
            "gemini-4-neon-low",
            "gemini-4-neon-medium",
            "gemini-4-neon-high",
        ]
    )
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", rank)

    selected = cloud_routing.select_agy_model(
        initialized_orchestrator,
        "developer_senior",
        "implement task",
        "auto:gemini-neon-medium",
    )

    assert selected == "gemini-4-neon-low"
    assert rank.call_count == 1
