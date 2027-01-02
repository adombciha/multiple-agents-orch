"""router_backend "gemini" ranks candidates through Google's Decisions API (#191)."""

import argparse
import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import model_router, ollama_client, ollama_endpoint
from orchestrator.cli.main import _cmd_status
from orchestrator.core.config import DEFAULT_CONFIG

CANDIDATES = ["a", "b"]
URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
KEY = "test-secret-key-xyz"
HEADERS = {"x-goog-api-key": KEY}


@pytest.fixture(autouse=True)
def isolated_router(monkeypatch):
    monkeypatch.setattr(model_router, "_router_cooldowns", {})
    monkeypatch.setattr(model_router, "_router_off_reported", set())
    monkeypatch.setattr(model_router, "_router_config_warned", set(), raising=False)


@pytest.fixture
def discover(monkeypatch):
    mock = Mock(return_value={"d3:4b", *CANDIDATES})
    monkeypatch.setattr(ollama_client, "discover_installed_ollama_models", mock)
    return mock


@pytest.fixture
def app(initialized_orchestrator, discover, monkeypatch):
    initialized_orchestrator.config["router_backend"] = "gemini"
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    return initialized_orchestrator


@pytest.fixture
def post(monkeypatch):
    mock = Mock(return_value=router_response())
    monkeypatch.setattr(ollama_client.requests, "post", mock)
    return mock


@pytest.fixture
def local_post(monkeypatch):
    """The Gemini path must never go through the local Ollama transport."""
    mock = Mock(side_effect=AssertionError("Gemini request sent through ollama_post"))
    monkeypatch.setattr(ollama_client, "ollama_post", mock)
    return mock


@pytest.fixture
def warning(monkeypatch):
    mock = Mock()
    monkeypatch.setattr("orchestrator.core.log.log_warning", mock)
    return mock


def router_response():
    answer = {"choice": "a", "confidence": 0.8, "probabilities": {"a": 0.8, "b": 0.2}}
    return Mock(
        status_code=200,
        json=Mock(return_value={"answers": {"selected_model": answer}}),
    )


def route(app, summary="summary"):
    return model_router.route_ollama_model_with_router(
        app, "architect", CANDIDATES, summary
    )


def test_gemini_router_sends_input_and_key_header_to_decisions_endpoint(
    app, post, local_post
):
    assert route(app) == CANDIDATES

    post.assert_called_once()
    local_post.assert_not_called()
    assert post.call_args.args == (URL,)
    kwargs = post.call_args.kwargs
    assert kwargs["headers"] == HEADERS
    assert "timeout" in kwargs
    assert kwargs["allow_redirects"] is False
    body = kwargs["json"]
    assert body["model"] == "gemini-decision-1"
    assert body["input"] == "Role: architect. Task: summary"
    assert "state" not in body
    assert set(body["questions"]["selected_model"]["criteria"]) == set(CANDIDATES)


def test_gemini_router_uses_configured_model(app, post, local_post):
    app.config["gemini_router_model"] = "gemini-decision-2"

    assert route(app) == CANDIDATES

    local_post.assert_not_called()
    assert post.call_args.kwargs["json"]["model"] == "gemini-decision-2"


def test_gemini_router_does_not_need_local_router_installed(
    app, discover, post, local_post
):
    discover.return_value = set(CANDIDATES)

    assert route(app) == CANDIDATES

    local_post.assert_not_called()
    assert post.call_args.args == (URL,)


@pytest.mark.parametrize(
    "outcome",
    [
        Mock(status_code=500, text="err"),
        ollama_client.requests.Timeout(),
        Mock(status_code=200, json=Mock(return_value={})),
    ],
    ids=["http-500", "timeout", "invalid-probabilities"],
)
def test_gemini_router_falls_back_on_failure(app, post, local_post, outcome):
    post.side_effect = [outcome]

    assert route(app) is None

    post.assert_called_once()
    local_post.assert_not_called()
    assert URL in model_router._router_cooldowns
    if isinstance(outcome, ollama_client.requests.Timeout):
        assert app.state["ollama_router_timeouts"]["count"] == 1


@pytest.mark.parametrize("value", [None, "", "  "])
def test_gemini_router_without_key_warns_once_and_uses_static_order(
    app, post, local_post, warning, monkeypatch, value
):
    if value is None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("GEMINI_API_KEY", value)

    assert route(app, "first") is None
    assert route(app, "second") is None

    post.assert_not_called()
    local_post.assert_not_called()
    warning.assert_called_once()
    assert "GEMINI_API_KEY" in warning.call_args.args[0]


def test_gemini_router_rejects_a_malformed_key_without_quoting_it(
    app, post, local_post, warning, monkeypatch
):
    """requests would echo a bad header value in its error, and that gets logged."""
    monkeypatch.setenv("GEMINI_API_KEY", f"{KEY}\nsecond-line")

    assert route(app) is None

    post.assert_not_called()
    local_post.assert_not_called()
    warning.assert_called_once()
    assert "GEMINI_API_KEY" in warning.call_args.args[0]
    assert KEY not in warning.call_args.args[0]


def test_gemini_timeout_streak_warning_names_gemini_settings(
    app, post, local_post, warning
):
    post.side_effect = ollama_client.requests.Timeout()
    for number in range(model_router.ROUTER_MAX_CONSECUTIVE_TIMEOUTS):
        model_router._router_cooldowns.clear()
        assert route(app, f"summary {number}") is None

    (streak,) = [
        c.args[0] for c in warning.call_args_list if "consecutive timeouts" in c.args[0]
    ]
    assert streak.startswith("Gemini router reached")
    assert "gemini_router_model or router_backend" in streak
    assert "ollama_url" not in streak


def test_unknown_router_backend_warns_once_and_uses_static_order(
    app, post, local_post, warning
):
    app.config["router_backend"] = "gemeni"

    assert route(app, "first") is None
    assert route(app, "second") is None

    post.assert_not_called()
    local_post.assert_not_called()
    warning.assert_called_once()
    assert "'gemeni'" in warning.call_args.args[0]


def test_gemini_key_never_appears_in_logs_state_or_status(app, post, capsys):
    post.side_effect = [
        router_response(),
        Mock(status_code=500, text="err"),
        ollama_client.requests.Timeout("timed out"),
    ]
    for summary, expected in (("ok", CANDIDATES), ("500", None), ("slow", None)):
        model_router._router_cooldowns.clear()
        assert route(app, summary) == expected
    assert [c.kwargs["headers"] for c in post.call_args_list] == [HEADERS] * 3

    app.save_state()
    _cmd_status(app, argparse.Namespace())
    output = capsys.readouterr()

    for path in app.ai_dir.rglob("*"):
        if path.is_file():
            assert KEY.encode() not in path.read_bytes(), path
    for text in (
        output.out + output.err,
        json.dumps(app.state, default=str),
        repr(app._router_routing_cache),
    ):
        assert KEY not in text


def test_default_router_backend_is_ollama(initialized_orchestrator, discover, post):
    assert DEFAULT_CONFIG["router_backend"] == "ollama"
    assert DEFAULT_CONFIG["gemini_router_model"] == "gemini-decision-1"
    app = initialized_orchestrator
    app.config.pop("router_backend")

    assert route(app) == CANDIDATES

    url = f"{ollama_endpoint.resolve(app)}/v1/systemone"
    assert post.call_args.args[0] == url
    assert "state" in post.call_args.kwargs["json"]
    assert "input" not in post.call_args.kwargs["json"]
    assert "headers" not in post.call_args.kwargs


def _ranking_response(choice, probabilities, confidence=0.8):
    answer = {
        "choice": choice,
        "confidence": confidence,
        "probabilities": probabilities,
    }
    return Mock(
        status_code=200,
        json=Mock(return_value={"answers": {"selected_model": answer}}),
    )


def test_gemini_router_reorders_candidates_and_excludes_local_router(
    app, post, local_post
):
    post.return_value = _ranking_response("b", {"a": 0.25, "b": 0.75}, confidence=0.75)

    ranked = model_router.route_ollama_model_with_router(
        app,
        "architect",
        ["d3:4b", "a", "b"],
        "design review",
        criteria={"d3:4b": "router", "a": "alpha model", "b": "beta model"},
    )

    assert ranked == ["b", "a"]
    local_post.assert_not_called()
    sent_criteria = post.call_args.kwargs["json"]["questions"]["selected_model"][
        "criteria"
    ]
    assert sent_criteria == {"a": "alpha model", "b": "beta model"}


def test_gemini_router_strips_whitespace_around_api_key(
    app, post, local_post, monkeypatch
):
    monkeypatch.setenv("GEMINI_API_KEY", f"  {KEY}\t ")

    assert route(app) == CANDIDATES

    local_post.assert_not_called()
    assert post.call_args.kwargs["headers"] == HEADERS


@pytest.mark.parametrize("backend", ["gemini", "unknown-backend"])
def test_router_disabled_skips_backend_checks_and_warnings(
    app, post, local_post, warning, monkeypatch, backend
):
    app.config["ollama_router_enabled"] = False
    app.config["router_backend"] = backend
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    assert route(app) is None

    post.assert_not_called()
    local_post.assert_not_called()
    warning.assert_not_called()


def test_gemini_router_retries_context_error_without_descriptions_through_gemini(
    app, post, local_post
):
    post.side_effect = [
        Mock(status_code=400, text="context length exceeded"),
        router_response(),
    ]

    ranked = model_router.route_ollama_model_with_router(
        app,
        "architect",
        CANDIDATES,
        "long task",
        criteria={"a": "detailed alpha", "b": "detailed beta"},
    )

    assert ranked == CANDIDATES
    assert post.call_count == 2
    local_post.assert_not_called()
    first_body = post.call_args_list[0].kwargs["json"]
    retry_call = post.call_args_list[1]
    assert first_body["questions"]["selected_model"]["criteria"] == {
        "a": "detailed alpha",
        "b": "detailed beta",
    }
    assert retry_call.args == (URL,)
    assert retry_call.kwargs["headers"] == HEADERS
    assert retry_call.kwargs["allow_redirects"] is False
    retry_body = retry_call.kwargs["json"]
    assert "input" in retry_body and "state" not in retry_body
    assert retry_body["questions"]["selected_model"]["criteria"] == {
        "a": None,
        "b": None,
    }


def test_gemini_router_respects_timeout_and_max_payload_chars(app, post, local_post):
    app.config["ollama_router_timeout"] = 25
    assert route(app, "custom timeout") == CANDIDATES
    assert post.call_args.kwargs["timeout"] == 25

    app.config["ollama_router_max_payload_chars"] = 10
    assert route(app, "payload too large") is None
    assert post.call_count == 1
    local_post.assert_not_called()


def test_switching_router_backend_retries_after_timeout_streak_and_isolates_cooldown(
    app, post
):
    post.side_effect = ollama_client.requests.Timeout()
    for number in range(model_router.ROUTER_MAX_CONSECUTIVE_TIMEOUTS):
        model_router._router_cooldowns.clear()
        assert route(app, f"timeout {number}") is None

    # Gemini is now off for this request; a 4th Gemini call does not hit the network.
    model_router._router_cooldowns.clear()
    assert route(app, "skipped") is None
    assert post.call_count == model_router.ROUTER_MAX_CONSECUTIVE_TIMEOUTS

    # Switching to Ollama changes the streak key, so routing tries Ollama and succeeds.
    app.config["router_backend"] = "ollama"
    post.side_effect = None
    post.return_value = router_response()
    assert route(app, "switched to ollama") == CANDIDATES
    assert post.call_count == model_router.ROUTER_MAX_CONSECUTIVE_TIMEOUTS + 1
    assert post.call_args.args[0].endswith("/v1/systemone")
    assert "ollama_router_timeouts" not in app.state

    # A Gemini cooldown does not block the Ollama backend.
    app.config["router_backend"] = "gemini"
    post.return_value = Mock(status_code=500, text="server error")
    assert route(app, "gemini 500") is None
    assert URL in model_router._router_cooldowns

    app.config["router_backend"] = "ollama"
    post.return_value = router_response()
    assert route(app, "ollama while gemini cooling down") == CANDIDATES
    assert post.call_args.args[0].endswith("/v1/systemone")


def test_gemini_router_cache_key_separates_configured_models(app, post, local_post):
    post.side_effect = [
        _ranking_response("a", {"a": 0.8, "b": 0.2}),
        _ranking_response("b", {"a": 0.2, "b": 0.8}),
    ]

    assert route(app, "same summary") == ["a", "b"]
    assert route(app, "same summary") == ["a", "b"]
    assert post.call_count == 1

    app.config["gemini_router_model"] = "gemini-decision-2"
    assert route(app, "same summary") == ["b", "a"]
    assert post.call_count == 2
    local_post.assert_not_called()


def test_gemini_router_failure_warning_uses_gemini_prefix_and_omits_body(
    app, post, local_post, warning
):
    post.return_value = Mock(status_code=500, text="upstream-internal-body-xyz")

    assert route(app) is None

    local_post.assert_not_called()
    warning.assert_called_once()
    message = warning.call_args.args[0]
    assert message.startswith("Gemini router failed (HTTP 500)")
    assert "upstream-internal-body-xyz" not in message
    assert KEY not in message


def test_gemini_router_ranks_cloud_candidates_with_require_installed_false(
    app, discover, post, local_post
):
    discover.return_value = {"gemma4:latest"}
    post.return_value = _ranking_response(
        "codex-deep", {"codex-fast": 0.3, "codex-deep": 0.7}
    )

    ranked = model_router.route_ollama_model_with_router(
        app,
        "architect",
        ["codex-fast", "codex-deep"],
        "cloud selection",
        criteria={"codex-fast": "quick", "codex-deep": "thorough"},
        require_installed=False,
    )

    assert ranked == ["codex-deep", "codex-fast"]
    local_post.assert_not_called()
    assert post.call_args.args == (URL,)
    assert post.call_args.kwargs["headers"] == HEADERS
