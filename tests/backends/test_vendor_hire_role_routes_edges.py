"""Edge cases for vendor firefighting limited to the role's route table."""

from __future__ import annotations

import time

import pytest

from orchestrator.backends import vendor_quota
from orchestrator.staff import scoring

OLLAMA = ["ollama", "auto"]
AGY = ["agy", "auto:gemini-neon-medium"]
CODEX = ["codex", "auto"]


@pytest.fixture
def struggling(initialized_orchestrator, monkeypatch):
    """A junior one retry from human review; codex outranks agy; no CLI probes."""
    app = initialized_orchestrator
    app.state["last_developer_role"] = "developer_junior"
    app.state["active_task_id"] = "T-1"
    probed: list[str] = []
    monkeypatch.setattr(
        vendor_quota,
        "check_vendor_quota",
        lambda orchestrator, backend: probed.append(backend),
    )
    monkeypatch.setattr(
        scoring,
        "get_vendor_rating",
        lambda config, backend, model: {"codex": 2.0, "agy": 1.0}.get(backend, 0.0),
    )
    task = {"id": "T-1", "revisions": app.config["max_revisions"] - 1}
    return app, task, probed


def _assert_staff_kept(app) -> None:
    assert "T-1" not in app.state.get("task_backend_overrides", {})
    assert app.get_backend("developer_junior") == "ollama"


@pytest.mark.parametrize("routes", [[], None], ids=["empty", "missing"])
def test_role_without_routes_hires_nobody(struggling, routes):
    app, task, probed = struggling
    if routes is None:
        del app.config["role_model_routes"]["developer_junior"]
    else:
        app.config["role_model_routes"]["developer_junior"] = routes

    assert app.maybe_hire_vendor(task) is None
    assert probed == []
    _assert_staff_kept(app)


def test_unreachable_ollama_does_not_hire_outside_the_route_table(struggling):
    app, task, probed = struggling
    task["revisions"] = 0
    app.state["ollama_reachable"] = False
    app.config["role_model_routes"]["developer_junior"] = [OLLAMA]

    assert app.maybe_hire_vendor(task) is None
    assert probed == []
    _assert_staff_kept(app)


def test_cooling_down_routed_vendor_yields_to_the_next_routed_one(struggling):
    app, task, _ = struggling
    app.config["role_model_routes"]["developer_junior"] = [OLLAMA, AGY, CODEX]
    app.state["quota_exhausted_backends"] = {"codex": time.time() + 300}

    assert app.maybe_hire_vendor(task) == "agy"
    assert app.state["task_backend_overrides"]["T-1"] == "agy"


def test_cooling_down_only_routed_vendor_does_not_open_an_unrouted_one(struggling):
    app, task, probed = struggling
    app.config["role_model_routes"]["developer_junior"] = [OLLAMA, AGY]
    app.state["quota_exhausted_backends"] = {"agy": time.time() + 300}

    assert app.maybe_hire_vendor(task) is None
    assert probed == []
    _assert_staff_kept(app)


def test_exhausted_quota_probe_does_not_fall_back_to_an_unrouted_vendor(
    struggling, monkeypatch
):
    app, task, _ = struggling
    app.config["role_model_routes"]["developer_junior"] = [OLLAMA, CODEX]
    probed: list[str] = []

    def exhausted(orchestrator, backend):
        probed.append(backend)
        return False

    monkeypatch.setattr(vendor_quota, "check_vendor_quota", exhausted)

    assert app.maybe_hire_vendor(task) is None
    assert probed == ["codex"]
    _assert_staff_kept(app)


def test_unrouted_vendor_expired_cooldown_is_left_alone(struggling):
    app, task, _ = struggling
    app.config["role_model_routes"]["developer_junior"] = [OLLAMA, AGY]
    app.state["quota_exhausted_backends"] = {"codex": 1.0}
    app.state["failed_model_routes"] = ["codex/auto"]

    assert app.maybe_hire_vendor(task) == "agy"
    assert app.state["quota_exhausted_backends"] == {"codex": 1.0}
    assert app.state["failed_model_routes"] == ["codex/auto"]


@pytest.mark.parametrize(
    ("junior_routes", "middle_routes", "expected"),
    [
        ([OLLAMA], [OLLAMA, CODEX], "codex"),
        ([OLLAMA, CODEX], [OLLAMA], None),
    ],
    ids=["promoted-role-has-vendor", "only-original-role-has-vendor"],
)
def test_promoted_developer_is_judged_by_the_promoted_roles_routes(
    struggling, junior_routes, middle_routes, expected
):
    app, task, _ = struggling
    app.state["task_developer_promotions"] = {
        "T-1": {"developer_junior": "developer_middle"}
    }
    app.config["backends"]["developer_middle"] = "ollama"  # still internal staff
    app.config["role_model_routes"]["developer_junior"] = junior_routes
    app.config["role_model_routes"]["developer_middle"] = middle_routes

    assert app.maybe_hire_vendor(task) == expected
    assert app.state.get("task_backend_overrides", {}).get("T-1") == expected
