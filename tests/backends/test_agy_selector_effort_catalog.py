"""Issue #60 through the real AGY resolver: only the catalog and router are faked."""

import time
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, cloud_routing, model_router


@pytest.mark.parametrize(
    ("catalog", "selector", "expected"),
    [
        # nearest lower effort, not simply the lowest one
        (
            ("gemini-4-neon-low", "gemini-4-neon-medium"),
            "auto:gemini-neon-high",
            "gemini-4-neon-medium",
        ),
        (
            ("gemini-4-neon-low", "gemini-4-neon-high"),
            "auto:gemini-neon-medium",
            "gemini-4-neon-low",
        ),
        # newest version of the wanted effort, even if other efforts are older
        (
            (
                "gemini-3-neon-low",
                "gemini-3-neon-medium",
                "gemini-4-neon-medium",
                "gemini-3-neon-high",
            ),
            "auto:gemini-neon-medium",
            "gemini-4-neon-medium",
        ),
        # non-gemini families use a different ID shape
        (
            ("claude-sonnet-5-low", "claude-sonnet-5-medium"),
            "auto:claude-sonnet-medium",
            "claude-sonnet-5-medium",
        ),
        # a single listed effort is used whatever the selector asks for
        (("gemini-4-neon-high",), "auto:gemini-neon-low", "gemini-4-neon-high"),
    ],
)
@pytest.mark.parametrize("ranking", [None, []])
def test_unranked_selection_from_catalog(
    initialized_orchestrator, monkeypatch, catalog, selector, expected, ranking
):
    monkeypatch.setattr(backends, "_agy_models_cache", (time.monotonic(), catalog))
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=ranking)
    )

    selected = cloud_routing.select_agy_model(
        initialized_orchestrator, "developer_senior", "implement task", selector
    )

    assert selected == expected


def test_first_valid_ranked_model_wins_over_selector_effort(
    initialized_orchestrator, monkeypatch
):
    catalog = ("gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high")
    monkeypatch.setattr(backends, "_agy_models_cache", (time.monotonic(), catalog))
    monkeypatch.setattr(
        model_router,
        "route_ollama_model_with_router",
        Mock(return_value=["bogus", "gemini-4-neon-high"]),
    )

    selected = cloud_routing.select_agy_model(
        initialized_orchestrator,
        "developer_senior",
        "implement task",
        "auto:gemini-neon-medium",
    )

    assert selected == "gemini-4-neon-high"
