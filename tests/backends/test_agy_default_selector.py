"""The default AGY selector must exist in the current catalog (issue #56)."""

import copy
import json
from unittest.mock import Mock

import pytest

from orchestrator import DEFAULT_CONFIG, AgentOrchestrator
from orchestrator.backends import backends, cloud_routing, model_router
from orchestrator.core.config import migrate_legacy_config
from tests.helpers.ai_company import write_ai_company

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
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    app = Mock(_get_compact_task_summary=Mock(return_value="task"))

    with pytest.raises(cloud_routing.ModelDiscoveryError) as captured:
        cloud_routing.select_agy_model(app, "ra", "task", RETIRED)

    assert captured.value.kind == "no_match"
    warning.assert_called_once()
    for message in (str(captured.value), warning.call_args.args[0]):
        assert RETIRED in message
        assert "gemini-4-neon-medium" in message
        assert CARBON not in message


def test_migration_handles_all_retired_efforts_pinned_models_and_partial_configs():
    values = {
        "role_models": {
            "ra": "auto:gemini-flash-low",
            "sales": "auto:gemini-flash-high",
            "sre": "auto:gemini-hydrogen-medium",
        },
        "role_model_tiers": {
            "manager": ["auto", "auto:gemini-flash-low", "gemini-3.8-flash-medium"],
        },
        "role_model_routes": {
            "ra": [
                ["agy", "auto:gemini-flash-low"],
                ["agy", "gemini-3.8-flash-medium"],
                ["codex", "auto:gemini-flash-medium"],
            ],
        },
        "model_tiers": {
            "agy": [
                "auto:gemini-flash-low",
                "gemini-3.8-flash-medium",
                "auto:claude-sonnet-medium",
            ],
        },
    }

    migrated = migrate_legacy_config(values)

    assert migrated == {
        "role_models": {
            "ra": "auto:gemini-neon-low",
            "sales": "auto:gemini-neon-high",
            "sre": "auto:gemini-hydrogen-medium",
        },
        "role_model_tiers": {
            "manager": ["auto", "auto:gemini-neon-low", "gemini-3.8-flash-medium"],
        },
        "role_model_routes": {
            "ra": [
                ["agy", "auto:gemini-neon-low"],
                ["agy", "gemini-3.8-flash-medium"],
                ["codex", "auto:gemini-flash-medium"],
            ],
        },
        "model_tiers": {
            "agy": [
                "auto:gemini-neon-low",
                "gemini-3.8-flash-medium",
                "auto:claude-sonnet-medium",
            ],
        },
    }
    assert migrate_legacy_config({}) == {}
    assert migrate_legacy_config({"role_models": {"ra": "auto:gemini-flash-low"}}) == {
        "role_models": {"ra": "auto:gemini-neon-low"}
    }


def test_migration_combines_legacy_models_and_retired_selectors_in_one_pass():
    values = {
        "role_model_tiers": {
            "manager": ["Gemini 3.5 Flash (Medium)", "auto:gemini-flash-low"],
        },
        "role_model_routes": {
            "manager": [
                ["claude", "claude-3-7-sonnet"],
                ["agy", "auto:gemini-flash-high"],
            ],
            "ra": [["grok", "grok-4.5"], ["agy", "auto:gemini-flash-high"]],
        },
        "model_tiers": {
            "agy": ["Gemini 3.5 Flash (Medium)", "auto:gemini-flash-low"],
        },
    }

    migrated = migrate_legacy_config(values)

    assert migrated["role_model_tiers"]["manager"] == [
        CURRENT,
        "auto:gemini-neon-low",
    ]
    assert migrated["role_model_routes"]["manager"] == [
        ["codex", "auto"],
        ["agy", "auto:gemini-neon-high"],
    ]
    assert migrated["role_model_routes"]["ra"] == [
        ["agy", "auto:gemini-neon-high"],
    ]
    assert migrated["model_tiers"]["agy"] == [CURRENT, "auto:gemini-neon-low"]


def test_load_config_and_state_migration_is_idempotent_on_second_load(
    tmp_path, no_git, monkeypatch
):
    write_ai_company(
        tmp_path,
        config_overrides={
            "role_models": {"ra": "auto:gemini-flash-low"},
            "role_model_tiers": {"ra": ["auto:gemini-flash-high"]},
            "role_model_routes": {
                "ra": [["agy", RETIRED], ["ollama", "auto"]],
            },
            "model_tiers": {"agy": [RETIRED]},
        },
    )
    config_path = tmp_path / ".ai-company" / "config.json"

    app = AgentOrchestrator(tmp_path)
    app.load_config_and_state()
    migrated_text = config_path.read_text(encoding="utf-8")

    write_atomic = Mock(
        side_effect=AssertionError("second load must not rewrite config")
    )
    monkeypatch.setattr("orchestrator.staff.scoring._write_atomic", write_atomic)

    second_app = AgentOrchestrator(tmp_path)
    second_app.load_config_and_state()

    write_atomic.assert_not_called()
    assert config_path.read_text(encoding="utf-8") == migrated_text
    assert second_app.config["role_models"]["ra"] == "auto:gemini-neon-low"
    assert second_app.config["role_model_tiers"]["ra"] == ["auto:gemini-neon-high"]


def test_select_agy_model_filters_prohibited_models_from_no_match_warning(monkeypatch):
    monkeypatch.setattr(backends, "_agy_models_cache", None)
    monkeypatch.setattr(cloud_routing, "_catalog_failures", {})
    prohibited = (
        "gemini-4-carbon-high",
        "gemini-argon-high",
        "gemini-pro-orchestrator",
        "claude-fable-medium",
    )
    allowed = ("gemini-4-neon-medium", "claude-sonnet-5-5-medium")
    output = "".join(f"{name}\tDisplay name\n" for name in (*prohibited, *allowed))
    monkeypatch.setattr(
        cloud_routing.subprocess,
        "run",
        Mock(return_value=Mock(returncode=0, stdout=output)),
    )
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    app = Mock(_get_compact_task_summary=Mock(return_value="task"))

    with pytest.raises(cloud_routing.ModelDiscoveryError) as captured:
        cloud_routing.select_agy_model(app, "ra", "task", "auto:claude-opus-medium")

    assert captured.value.kind == "no_match"
    warning.assert_called_once()
    for message in (str(captured.value), warning.call_args.args[0]):
        assert "auto:claude-opus-medium" in message
        for name in allowed:
            assert name in message
        for name in prohibited:
            assert name not in message


def test_select_agy_model_no_match_reports_none_when_cache_unpopulated(monkeypatch):
    monkeypatch.setattr(backends, "_agy_models_cache", None)
    monkeypatch.setattr(
        backends,
        "resolve_agy_model",
        Mock(side_effect=RuntimeError("unresolved")),
    )
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    app = Mock(_get_compact_task_summary=Mock(return_value="task"))

    with pytest.raises(cloud_routing.ModelDiscoveryError) as captured:
        cloud_routing.select_agy_model(app, "ra", "task", RETIRED)

    assert captured.value.kind == "no_match"
    warning.assert_called_once()
    for message in (str(captured.value), warning.call_args.args[0]):
        assert RETIRED in message
        assert "available: none" in message


@pytest.mark.parametrize(
    ("stdout", "expected_kind"),
    [
        ("\n", "empty"),
        (f"{CARBON}\tCarbon\n", "policy_excluded"),
    ],
)
def test_select_agy_model_propagates_non_no_match_errors_without_warning(
    monkeypatch, stdout, expected_kind
):
    monkeypatch.setattr(backends, "_agy_models_cache", None)
    monkeypatch.setattr(cloud_routing, "_catalog_failures", {})
    monkeypatch.setattr(
        cloud_routing.subprocess,
        "run",
        Mock(return_value=Mock(returncode=0, stdout=stdout)),
    )
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    app = Mock(_get_compact_task_summary=Mock(return_value="task"))

    with pytest.raises(cloud_routing.ModelDiscoveryError) as captured:
        cloud_routing.select_agy_model(app, "ra", "task", CURRENT)

    assert captured.value.kind == expected_kind
    warning.assert_not_called()


def test_select_agy_model_resolves_default_selector_without_warning(
    current_catalog, monkeypatch
):
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    monkeypatch.setattr(
        model_router,
        "route_ollama_model_with_router",
        Mock(return_value=["gemini-4-neon-medium"]),
    )
    app = Mock(_get_compact_task_summary=Mock(return_value="task"))

    selected = cloud_routing.select_agy_model(
        app, "ra", "task", DEFAULT_CONFIG["role_models"]["ra"]
    )

    assert selected == "gemini-4-neon-medium"
    warning.assert_not_called()
