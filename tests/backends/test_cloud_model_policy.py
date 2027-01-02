"""Enforce the owner's model exclusions without making model calls."""

from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, cloud_routing, model_router


@pytest.mark.parametrize(
    "model",
    [
        "gpt-6-astra",
        "gpt-9-astra-preview",
        "Gemini Argon (High)",
        "claude-fable-5-2",
        "Claude (Fable)",
        "gemini-4-carbon-high",
        "gemini-pro-orchestrator",
        "Orchestrator (Carbon)",
        "gemini-4-neon-xhigh",
        "Gemini 4 Neon (XHigh)",
        "GPT-6-ASTRA",
        None,
        "auto",
    ],
)
def test_prohibited_families_and_unresolved_defaults_are_not_allowed(model):
    assert not cloud_routing.cloud_model_allowed(model)


@pytest.mark.parametrize(
    "model",
    [
        "gemini-4-neon-high",
        "gemini-4-hydrogen-high",
        "claude-sonnet-5-5-high",
        "gpt-6-luna",
        "gemini-3.8-flash-medium",
        # The Carbon orchestrator is blocked by its exact ID; its Neon sibling is not Carbon.
        "gemini-pro-orchestrator-neon",
        "Orchestrator (Neon)",
    ],
)
def test_allowed_models_still_pass(model):
    assert cloud_routing.cloud_model_allowed(model) is True


@pytest.mark.parametrize(
    "role", ["architect", "reviewer", "manager", "developer_senior"]
)
def test_codex_filters_before_scoring_and_discards_prohibited_cache(
    initialized_orchestrator, monkeypatch, role
):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "_get_compact_task_summary", Mock(return_value="task"))
    app._cloud_route_choices = {("codex", role, "task"): ("gpt-6-astra", "high")}
    monkeypatch.setattr(
        cloud_routing,
        "discover_codex_models",
        Mock(
            return_value={
                "gpt-6-astra": {},
                "gpt-6-luna": {},
                "gpt-6.1-sol": {},
            }
        ),
    )
    rank = Mock(return_value=["gpt-6-astra", "gpt-6-luna"])
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", rank)
    assert cloud_routing.select_codex_model(app, role, "task")[0] == "gpt-6-luna"
    assert "gpt-6-astra" not in rank.call_args.args[2]
    if role.startswith("developer"):
        assert rank.call_args.args[2] == ["gpt-6-luna", "gpt-6.1-sol"]


@pytest.mark.parametrize("catalog", [{}, {"gpt-6-astra": {}}])
def test_empty_allowed_codex_catalog_never_launches_implicit_default(
    initialized_orchestrator, monkeypatch, catalog
):
    monkeypatch.setattr(
        cloud_routing, "discover_codex_models", Mock(return_value=catalog)
    )
    run = Mock()
    monkeypatch.setattr(backends, "run_model_cli", run)
    with pytest.raises(RuntimeError, match="No allowed Codex models"):
        backends.call_codex(
            initialized_orchestrator, "task", role="architect", model="auto"
        )
    run.assert_not_called()


@pytest.mark.parametrize(
    "backend,model",
    [
        ("codex", "gpt-6-astra"),
        ("agy", "gemini-argon-high"),
        ("agy", "claude-fable-5-2"),
        ("agy", "gemini-4-carbon-high"),
        ("agy", "gemini-pro-orchestrator"),
        ("agy", "gemini-4-neon-xhigh"),
    ],
)
def test_explicit_prohibited_models_cannot_launch(
    initialized_orchestrator, monkeypatch, backend, model
):
    run = Mock()
    monkeypatch.setattr(backends.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="prohibited"):
        getattr(backends, f"call_{backend}")(
            initialized_orchestrator,
            "task",
            role="architect",
            model=model,
        )
    run.assert_not_called()


def test_agy_alias_cannot_bypass_exclusion(monkeypatch):
    monkeypatch.setitem(backends.AGY_MODEL_ALIASES, "test-alias", "Claude Fable (High)")
    with pytest.raises(RuntimeError, match="prohibited"):
        backends.resolve_agy_model("test-alias")


def test_agy_cache_and_ranked_choices_must_stay_in_allowed_candidates(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    selector = "auto:gemini-flash-medium"
    monkeypatch.setattr(app, "_get_compact_task_summary", Mock(return_value="task"))
    app._cloud_route_choices = {
        ("agy", "architect", "task", selector): "gemini-argon-high"
    }
    monkeypatch.setattr(
        backends,
        "resolve_agy_model",
        Mock(
            side_effect=[
                "gemini-argon-high",
                "gemini-3.8-flash-medium",
                "claude-fable-5-2",
            ]
        ),
    )
    rank = Mock()
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", rank)
    assert (
        cloud_routing.select_agy_model(app, "architect", "task", selector)
        == "gemini-3.8-flash-medium"
    )
    rank.assert_not_called()


@pytest.mark.parametrize(
    "selector",
    [
        "auto:gemini-argon-high",
        "auto:claude-fable-high",
        "auto:gemini-carbon-high",
        "auto:gemini-neon-xhigh",
    ],
)
def test_prohibited_agy_families_never_reach_catalog_or_scoring(
    initialized_orchestrator, monkeypatch, selector
):
    resolve = Mock()
    monkeypatch.setattr(backends, "resolve_agy_model", resolve)
    with pytest.raises(RuntimeError, match="prohibited"):
        cloud_routing.select_agy_model(
            initialized_orchestrator, "architect", "task", selector
        )
    resolve.assert_not_called()


def test_capacity_fallback_skips_all_prohibited_families(initialized_orchestrator):
    app = initialized_orchestrator
    app.config["role_model_tiers"]["architect"] = [
        "gpt-6.1-sol",
        "gpt-6-astra",
        "gemini-argon-high",
        "claude-fable-5-2",
        "gemini-4-carbon-high",
        "gpt-6-luna",
    ]
    assert (
        backends.token_fallback_model(app, "architect", RuntimeError("token limit"))
        == "gpt-6-luna"
    )
    app.config["role_model_tiers"]["architect"].pop()
    assert (
        backends.token_fallback_model(app, "architect", RuntimeError("token limit"))
        is None
    )


@pytest.mark.parametrize("role", ["developer_senior", "developer_middle"])
@pytest.mark.parametrize("model", ["gpt-6.1-sol", "gpt-99-sol"])
def test_developer_sol_is_discovered_and_scored_at_runtime(
    initialized_orchestrator, monkeypatch, role, model
):
    app = initialized_orchestrator
    monkeypatch.setattr(
        cloud_routing,
        "discover_codex_models",
        Mock(
            return_value={
                model: {
                    "supported_reasoning_levels": [
                        {"effort": "low"},
                        {"effort": "high"},
                    ]
                },
                "gpt-6-luna": {},
                "gpt-6-astra": {},
                "gpt-6-terra": {},
            }
        ),
    )
    rank = Mock(side_effect=[[model], ["high"]])
    monkeypatch.setattr(model_router, "route_ollama_model_with_router", rank)
    run = Mock(return_value=Mock(returncode=0, stdout="result", stderr=""))
    monkeypatch.setattr(backends, "run_model_cli", run)
    assert backends.call_codex(app, "task", role=role, model="auto") == "result"
    assert rank.call_args_list[0].args[2] == [model, "gpt-6-luna"]
    assert model in run.call_args.args[0]
    assert "model_reasoning_effort='high'" in run.call_args.args[0]


@pytest.mark.parametrize("role", ["developer_senior", "developer_middle"])
def test_developer_explicit_and_cached_sol_are_allowed(
    initialized_orchestrator, monkeypatch, role
):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "_get_compact_task_summary", Mock(return_value="task"))
    app._cloud_route_choices = {("codex", role, "task"): ("gpt-6.1-sol", "medium")}
    catalog = Mock(return_value={"gpt-6.1-sol": {}})
    monkeypatch.setattr(cloud_routing, "discover_codex_models", catalog)
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", Mock(return_value=None)
    )
    run = Mock(return_value=Mock(returncode=0, stdout="result", stderr=""))
    monkeypatch.setattr(backends, "run_model_cli", run)
    assert backends.call_codex(app, "task", role=role, model="auto") == "result"
    assert backends.call_codex(app, "task", role=role, model="gpt-6.1-sol") == "result"
    catalog.assert_called_once()
    assert run.call_count == 2


def test_junior_sol_is_not_enabled_by_senior_policy(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    assert app.config["role_model_routes"]["developer_junior"] == [["ollama", "auto"]]
    run = Mock()
    monkeypatch.setattr(backends, "run_model_cli", run)
    with pytest.raises(RuntimeError, match="requires a Luna model"):
        backends.call_codex(app, "task", role="developer_junior", model="gpt-6.1-sol")
    run.assert_not_called()
