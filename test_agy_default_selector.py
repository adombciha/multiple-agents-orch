"""The default AGY selector must exist in the current catalog (issue #56)."""

import copy
import json
from unittest.mock import Mock

import pytest

from conftest import write_ai_company
from orchestrator import DEFAULT_CONFIG, AgentOrchestrator
from orchestrator.core import backends, cloud_routing
from orchestrator.core.config import migrate_legacy_config

RETIRED = "auto:gemini-flash-medium"
CURRENT = "auto:gemini-neon-medium"
CARBON = "gemini-4-carbon-high"
CATALOG = (
    "gemini-4-neon-low",
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gemini-4-hydrogen-medium",
    CARBON,
    "claude-sonnet-5-5-medium",
)


@pytest.fixture
def current_catalog(monkeypatch):
    monkeypatch.setattr(backends, "_agy_models_cache", None)
    monkeypatch.setattr(cloud_routing, "_catalog_failures", {})
    output = "".join(f"{name}\tDisplay name\n" for name in CATALOG)
    monkeypatch.setattr(
        cloud_routing.subprocess,
        "run",
        Mock(return_value=Mock(returncode=0, stdout=output)),
    )


def test_default_agy_selector_resolves_against_current_catalog_without_flash(
    current_catalog,
):
    config = DEFAULT_CONFIG
    assert backends.resolve_agy_model(config["role_models"]["ra"]) == (
        "gemini-4-neon-medium"
    )
    entries = list(config["model_tiers"]["agy"])
    entries += [
        model
        for role, model in config["role_models"].items()
        if config["role_model_backends"][role] == "agy"
    ]
    entries += [
        model
        for routes in config["role_model_routes"].values()
        for backend, model in routes
        if backend == "agy"
    ]
    entries += [
        model
        for models in config["role_model_tiers"].values()
        for model in models
        if model.startswith("auto:")
    ]
    for entry in entries + [backends.AGY_MODEL_ALIASES["gemini-3.5-flash"]]:
        resolved = backends.resolve_agy_model(entry)
        assert resolved in CATALOG and resolved != CARBON, entry


def test_migration_rewrites_retired_flash_selector():
    values = {
        "role_models": {"ra": RETIRED, "sre": "gemini-3.8-flash-medium"},
        "role_model_tiers": {"manager": ["auto", RETIRED]},
        "role_model_routes": {
            "manager": [["agy", RETIRED], ["codex", "auto"]],
            "custom": [["ollama", RETIRED]],
        },
        "model_tiers": {"agy": [RETIRED, "auto:gemini-flash-high"]},
    }
    original = copy.deepcopy(values)

    migrated = migrate_legacy_config(values)

    assert migrated == {
        "role_models": {"ra": CURRENT, "sre": "gemini-3.8-flash-medium"},
        "role_model_tiers": {"manager": ["auto", CURRENT]},
        "role_model_routes": {
            "manager": [["agy", CURRENT], ["codex", "auto"]],
            "custom": [["ollama", RETIRED]],
        },
        "model_tiers": {"agy": [CURRENT, "auto:gemini-neon-high"]},
    }
    assert values == original
    assert migrate_legacy_config(migrated) == migrated


def test_load_config_and_state_persists_selector_migration(tmp_path, no_git):
    write_ai_company(
        tmp_path,
        config_overrides={
            "role_models": {"ra": RETIRED},
            "role_model_routes": {"ra": [["agy", RETIRED], ["ollama", "auto"]]},
        },
    )
    config_path = tmp_path / ".ai-company" / "config.json"

    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()

    saved = config_path.read_text(encoding="utf-8")
    assert "gemini-flash" not in saved
    assert json.loads(saved)["role_models"]["ra"] == CURRENT
    assert app.config["role_models"]["ra"] == CURRENT


def test_unmatched_agy_selector_warns_with_available_models(
    current_catalog, monkeypatch
):
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.state.log_warning", warning)
    app = Mock(_get_compact_task_summary=Mock(return_value="task"))

    with pytest.raises(cloud_routing.ModelDiscoveryError) as captured:
        cloud_routing.select_agy_model(app, "ra", "task", RETIRED)

    assert captured.value.kind == "no_match"
    warning.assert_called_once()
    for message in (str(captured.value), warning.call_args.args[0]):
        assert RETIRED in message
        assert "gemini-4-neon-medium" in message
        assert CARBON not in message
