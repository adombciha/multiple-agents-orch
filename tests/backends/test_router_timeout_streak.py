"""A router that keeps timing out is skipped for the rest of the request (#185)."""

import argparse
import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, model_router, ollama_client, ollama_endpoint
from orchestrator.cli.main import _cmd_status
from orchestrator.cli.run_lifecycle import new_run_state
from orchestrator.core import status as status_module

CANDIDATES = ["a", "b"]


@pytest.fixture(autouse=True)
def isolated_router(monkeypatch):
    monkeypatch.setattr(model_router, "_router_cooldowns", {})
    monkeypatch.setattr(model_router, "_router_off_reported", set(), raising=False)


@pytest.fixture
def clock(monkeypatch):
    value = Mock(return_value=0.0)
    monkeypatch.setattr(backends.time, "monotonic", value)
    return value


@pytest.fixture
def app(initialized_orchestrator, monkeypatch):
    monkeypatch.setattr(
        ollama_client,
        "discover_installed_ollama_models",
        Mock(return_value={"d3:4b", *CANDIDATES}),
    )
    return initialized_orchestrator


@pytest.fixture
def post(monkeypatch):
    mock = Mock(side_effect=ollama_client.requests.Timeout())
    monkeypatch.setattr(ollama_client.requests, "post", mock)
    return mock


def router_response(candidates):
    return Mock(
        status_code=200,
        json=Mock(
            return_value={
                "answers": {
                    "selected_model": {
                        "choice": candidates[0],
                        "confidence": 0.8,
                        "probabilities": {
                            model: 0.8
                            if model == candidates[0]
                            else 0.2 / (len(candidates) - 1)
                            for model in candidates
                        },
                    }
                }
            }
        ),
    )


def route(app, summary):
    return model_router.route_ollama_model_with_router(
        app, "architect", CANDIDATES, summary
    )


def restart(app):
    """What a new process keeps: only what is on disk."""
    app.save_state()
    model_router._router_cooldowns = {}
    model_router._router_off_reported = set()
    app._router_routing_cache = {}
    app.load_config_and_state()


def stored(app):
    return json.loads(app.state_path.read_text()).get("ollama_router_timeouts")


def reach_off_state(app):
    for number in range(model_router.ROUTER_MAX_CONSECUTIVE_TIMEOUTS):
        assert route(app, f"summary {number}") is None
        restart(app)


def test_router_stops_waiting_after_consecutive_timeouts_across_processes(
    app, post, monkeypatch
):
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)
    for number in range(3):
        assert route(app, f"summary {number}") is None
        restart(app)

    assert post.call_count == 3
    assert stored(app)["count"] == 3
    for number in (3, 4):
        assert route(app, f"summary {number}") is None
        restart(app)

    assert post.call_count == 3
    assert any("3 consecutive timeouts" in str(c) for c in warning.call_args_list)


def test_router_success_after_slow_first_call_resets_streak(app, post, clock):
    assert route(app, "first") is None
    clock.return_value = model_router.ROUTER_COOLDOWN
    post.side_effect = None
    post.return_value = router_response(CANDIDATES)
    assert route(app, "second") == CANDIDATES
    assert "ollama_router_timeouts" not in app.state

    post.side_effect = ollama_client.requests.Timeout()
    for number in range(2):
        restart(app)
        assert route(app, f"later {number}") is None
    assert post.call_count == 4
    assert app.state["ollama_router_timeouts"]["count"] == 2


@pytest.mark.parametrize(
    "setting,value",
    [
        ("ollama_url", "http://other-endpoint:11434"),
        ("ollama_router_model", "other-router"),
        ("ollama_router_timeout", 30),
    ],
)
def test_router_streak_resets_when_endpoint_model_or_timeout_changes(
    app, post, setting, value
):
    ollama_client.discover_installed_ollama_models.return_value.add("other-router")
    reach_off_state(app)
    assert route(app, "still off") is None
    assert post.call_count == 3

    app.config[setting] = value
    assert route(app, "changed") is None
    assert post.call_count == 4
    assert app.state["ollama_router_timeouts"]["count"] == 1


@pytest.mark.parametrize(
    "response",
    [Mock(status_code=503, text="busy"), Mock(status_code=200, json=lambda: {})],
)
def test_non_timeout_router_failure_does_not_count(app, post, response):
    assert route(app, "timeout") is None
    before = dict(app.state["ollama_router_timeouts"])
    model_router._router_cooldowns.clear()
    post.side_effect = None
    post.return_value = response

    assert route(app, "other failure") is None

    assert post.call_count == 2
    assert app.state["ollama_router_timeouts"] == before
    assert model_router._router_cooldowns


def test_new_request_clears_router_streak():
    assert "ollama_router_timeouts" not in new_run_state()


def status_output(app, capsys):
    app.save_state()
    capsys.readouterr()
    _cmd_status(app, argparse.Namespace())
    return capsys.readouterr().out.splitlines()


def test_status_shows_router_off(app, post, capsys):
    lines = status_output(app, capsys)
    assert not any(line.startswith("Ollama router:") for line in lines)

    reach_off_state(app)

    lines = status_output(app, capsys)
    assert any(
        line.startswith("Ollama router: off for this request after 3 ")
        for line in lines
    )


@pytest.mark.parametrize(
    "value",
    [
        "x",
        ["x"],
        {"key": ["wrong"], "count": 3},
        {"count": "3"},
        {"count": "3"},
        ("matching key", "3"),
        ("matching key", True),
    ],
)
def test_corrupt_router_streak_counts_as_zero(app, post, capsys, value):
    if isinstance(value, tuple):
        url = f"{ollama_endpoint.resolve(app)}/v1/systemone"
        value = {"key": [url, "d3:4b", 10], "count": value[1]}
    app.state["ollama_router_timeouts"] = value
    status_output(app, capsys)

    assert route(app, "summary") is None

    post.assert_called_once()
    count = app.state["ollama_router_timeouts"]["count"]
    assert type(count) is int and count == 1


def test_router_off_logs_once_per_process_and_does_not_cache_none(
    app, post, monkeypatch
):
    reach_off_state(app)
    info = Mock()
    warning = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_info", info)
    monkeypatch.setattr("orchestrator.core.log.log_warning", warning)

    assert route(app, "repeated summary") is None
    assert route(app, "repeated summary") is None
    assert post.call_count == 3
    assert info.call_count == 1
    assert warning.call_count == 0

    app.config["ollama_router_timeout"] = 30
    post.side_effect = None
    post.return_value = router_response(CANDIDATES)
    assert route(app, "repeated summary") == CANDIDATES
    assert post.call_count == 4
    assert "ollama_router_timeouts" not in app.state


def test_router_stops_waiting_in_same_process_after_cooldowns(app, post, clock):
    for number in range(model_router.ROUTER_MAX_CONSECUTIVE_TIMEOUTS):
        assert route(app, f"same-proc {number}") is None
        clock.return_value += model_router.ROUTER_COOLDOWN

    assert post.call_count == 3
    assert app.state["ollama_router_timeouts"]["count"] == 3
    assert route(app, "same-proc after limit") is None
    assert post.call_count == 3


def test_context_error_retry_timeout_counts_toward_streak(app, post):
    post.side_effect = [
        Mock(status_code=400, text="context length exceeded"),
        ollama_client.requests.ReadTimeout(),
    ]
    assert route(app, "retry timeout") is None
    assert post.call_count == 2
    assert app.state["ollama_router_timeouts"]["count"] == 1


def test_timeout_subclasses_count_toward_streak(app, post, clock):
    post.side_effect = [
        ollama_client.requests.ConnectTimeout(),
        ollama_client.requests.ReadTimeout(),
        ollama_client.requests.Timeout(),
    ]
    for number in range(3):
        assert route(app, f"subclass {number}") is None
        clock.return_value += model_router.ROUTER_COOLDOWN

    assert app.state["ollama_router_timeouts"]["count"] == 3
    assert route(app, "subclass after limit") is None
    assert post.call_count == 3


def test_connection_error_and_local_resource_busy_do_not_increment_streak(app, post):
    assert route(app, "initial timeout") is None
    before = dict(app.state["ollama_router_timeouts"])

    model_router._router_cooldowns.clear()
    post.side_effect = ollama_client.requests.ConnectionError("refused")
    assert route(app, "connection error") is None
    assert app.state["ollama_router_timeouts"] == before
    assert model_router._router_cooldowns

    model_router._router_cooldowns.clear()
    post.side_effect = model_router.LocalResourceBusy("gpu busy")
    with pytest.raises(model_router.LocalResourceBusy):
        route(app, "busy")
    assert app.state["ollama_router_timeouts"] == before


def test_status_omits_router_line_below_threshold_and_places_it_after_pause_request(
    app, post, capsys
):
    app.state["tasks"] = [
        {"id": "T1", "status": "pending", "description": "Implement feature"}
    ]
    for number in range(model_router.ROUTER_MAX_CONSECUTIVE_TIMEOUTS - 1):
        assert route(app, f"below {number}") is None
        restart(app)

    lines = status_output(app, capsys)
    assert not any(line.startswith("Ollama router:") for line in lines)
    assert any("T1" in line for line in lines)

    assert route(app, "hit limit") is None
    lines = status_output(app, capsys)
    pause_idx = next(
        i for i, line in enumerate(lines) if line.startswith("Pause request:")
    )
    assert lines[pause_idx + 1].startswith(
        "Ollama router: off for this request after 3 "
    )


def test_write_snapshot_skip_if_unchanged_tracks_router_timeout_streak(
    app, post, clock
):
    status_module.write_snapshot(app)
    assert (
        status_module.read_snapshot(app.status_path).get("ollama_router_timeouts")
        is None
    )

    for number in range(model_router.ROUTER_MAX_CONSECUTIVE_TIMEOUTS):
        assert route(app, f"snap {number}") is None
        clock.return_value += model_router.ROUTER_COOLDOWN

    status_module.write_snapshot(app, skip_if_unchanged=True)
    snap = status_module.read_snapshot(app.status_path)
    assert snap["ollama_router_timeouts"]["count"] == 3

    app.state.pop("ollama_router_timeouts", None)
    status_module.write_snapshot(app, skip_if_unchanged=True)
    assert (
        status_module.read_snapshot(app.status_path).get("ollama_router_timeouts")
        is None
    )


@pytest.mark.parametrize("bad_count", [-1, -3, 3.0])
def test_corrupt_negative_and_float_counts_ignored_by_status_and_router(
    app, post, capsys, bad_count
):
    url = f"{ollama_endpoint.resolve(app)}/v1/systemone"
    app.state["ollama_router_timeouts"] = {
        "key": [url, "d3:4b", 10],
        "count": bad_count,
    }
    lines = status_output(app, capsys)
    assert not any(line.startswith("Ollama router:") for line in lines)

    assert route(app, "summary") is None
    post.assert_called_once()
    count = app.state["ollama_router_timeouts"]["count"]
    assert type(count) is int and count == 1
