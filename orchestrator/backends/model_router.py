"""Decision router client and timeout/cooldown circuit breaker."""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

import requests

from orchestrator.backends import ollama_client, ollama_endpoint
from orchestrator.backends.local_resources import LocalResourceBusy

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

_router_cooldowns: dict[str, float] = {}
ROUTER_COOLDOWN = 30
ROUTER_MAX_CONSECUTIVE_TIMEOUTS = 3
_router_off_reported: set[tuple[str | int | float, ...]] = set()
GEMINI_DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
_router_config_warned: set[str] = set()


def _router_streak_key(
    url: str, router_model: str, timeout: int | float
) -> list[str | int | float]:
    return [url, router_model, timeout]


def router_timeout_streak(
    state: Mapping[str, Any], key: list[str | int | float] | None = None
) -> int:
    """Stored consecutive router timeouts; 0 for another key or a corrupt value."""
    record = state.get("ollama_router_timeouts")
    if not isinstance(record, dict) or (key is not None and record.get("key") != key):
        return 0
    count = record.get("count")
    return count if type(count) is int and count >= 0 else 0


def _router_is_off(state: Mapping[str, Any], key: list[str | int | float]) -> bool:
    """Whether the streak reached the limit; say so once per process."""
    from orchestrator.core.log import log_info

    streak = router_timeout_streak(state, key)
    if streak < ROUTER_MAX_CONSECUTIVE_TIMEOUTS:
        return False
    if tuple(key) not in _router_off_reported:
        _router_off_reported.add(tuple(key))
        log_info(
            f"Ollama router is off for this request after {streak} consecutive "
            "timeouts; using static candidate order."
        )
    return True


def _record_router_timeout(
    orchestrator: AgentOrchestrator, key: list[str | int | float]
) -> None:
    from orchestrator.core.log import log_warning

    count = router_timeout_streak(orchestrator.state, key) + 1
    orchestrator.state["ollama_router_timeouts"] = {"key": key, "count": count}
    if count == ROUTER_MAX_CONSECUTIVE_TIMEOUTS:
        url, router_model, timeout = key
        label, settings = "Ollama", "ollama_router_model or ollama_url"
        if url == GEMINI_DECISIONS_URL:
            label, settings = "Gemini", "gemini_router_model or router_backend"
        log_warning(
            f"{label} router reached {count} consecutive timeouts at {url} "
            f"({router_model}, timeout {timeout}s); skipping it for the rest of this "
            "request and using static candidate order. Change ollama_router_timeout, "
            f"{settings}, or start a new request, to try it again."
        )


class RouterTarget(NamedTuple):
    backend: str
    url: str
    model: str
    headers: dict[str, str]
    input_field: str


def _warn_router_config_once(message: str) -> None:
    from orchestrator.core.log import log_warning

    if message not in _router_config_warned:
        _router_config_warned.add(message)
        log_warning(message)


def _router_target(orchestrator: AgentOrchestrator) -> RouterTarget | None:
    """Where the configured router_backend sends decisions; None means static order."""
    backend = orchestrator.config.get("router_backend", "ollama")
    if backend == "ollama":
        url = f"{ollama_endpoint.resolve(orchestrator)}/v1/systemone"
        model = orchestrator.config.get("ollama_router_model", "d3:4b")
        return RouterTarget(backend, url, model, {}, "state")
    if backend != "gemini":
        _warn_router_config_once(
            f"Unknown router_backend {backend!r}; use 'ollama' or 'gemini'. "
            "Using static candidate order."
        )
        return None
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    # requests quotes a rejected header value in its error, which would log the key.
    if not re.fullmatch(r"[!-~]+", key):
        problem = "is not a valid header value" if key else "is not set"
        _warn_router_config_once(
            f"router_backend is 'gemini' but GEMINI_API_KEY {problem}; "
            "using static candidate order."
        )
        return None
    model = orchestrator.config.get("gemini_router_model", "gemini-decision-1")
    headers = {"x-goog-api-key": key}
    return RouterTarget(backend, GEMINI_DECISIONS_URL, model, headers, "input")


def _router_post(
    orchestrator: AgentOrchestrator,
    target: RouterTarget,
    payload: dict[str, Any],
    timeout: int | float,
    role: str,
) -> requests.Response:
    if target.backend == "gemini":
        # Never ollama_post/ollama_endpoint.request: they can redirect to the local
        # Ollama URL. No HTTP redirects either: requests would forward the key header.
        return requests.post(
            target.url,
            json=payload,
            headers=target.headers,
            timeout=timeout,
            allow_redirects=False,
        )
    return ollama_client.ollama_post(
        orchestrator, target.url, json=payload, timeout=timeout, role=role
    )


def _valid_router_answer(
    choice: Any, probabilities: Any, confidence: Any, candidates: list[str]
) -> bool:
    def valid_probability(value: Any) -> bool:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and 0 <= value <= 1
        )

    return (
        choice in candidates
        and isinstance(probabilities, dict)
        and set(probabilities) == set(candidates)
        and all(valid_probability(value) for value in probabilities.values())
        and valid_probability(confidence)
        and math.isclose(sum(probabilities.values()), 1.0, abs_tol=0.01)
        and probabilities[choice] >= max(probabilities.values()) - 0.001
    )


def _build_router_payload(
    router_model: str,
    input_field: str,
    state_input: str,
    role: str,
    candidates: list[str],
    criteria: dict[str, str | None] | None,
    criteria_chars: int,
    include_descriptions: bool = True,
) -> dict[str, Any]:
    question: dict[str, Any] = {
        "type": "choice",
        "instructions": f"Select the best model for the role '{role}'.",
        "criteria": {
            candidate: (
                " ".join(desc.split())[:criteria_chars]
                if include_descriptions
                and criteria
                and isinstance((desc := criteria.get(candidate)), str)
                else None
            )
            for candidate in candidates
        },
    }
    return {
        "model": router_model,
        input_field: state_input,
        "questions": {"selected_model": question},
    }


def _router_payload_too_long(body: dict[str, Any], limit: int) -> bool:
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":"))) > limit


def _is_router_context_error(result: requests.Response) -> bool:
    detail = getattr(result, "text", "")
    text = " ".join(detail.split())[:300] if isinstance(detail, str) else ""
    return result.status_code == 400 and bool(
        re.search(r"context|length|token|too\s+long", text, re.I)
    )


def route_ollama_model_with_router(
    orchestrator: AgentOrchestrator,
    role: str,
    candidates: list[str],
    task_summary: str | None = None,
    *,
    criteria: dict[str, str | None] | None = None,
    require_installed: bool = True,
) -> list[str] | None:
    """Rank runtime candidates using the configured router's choice probabilities."""
    from orchestrator.core.log import log_info, log_warning

    if not orchestrator.config.get("ollama_router_enabled", True):
        return None
    local_router = orchestrator.config.get("ollama_router_model", "d3:4b")
    try:
        target = _router_target(orchestrator)
    except requests.ConnectionError as exc:
        log_info(str(exc))
        return None
    if target is None:
        return None
    url, router_model = target.url, target.model
    if time.monotonic() < _router_cooldowns.get(url, 0):
        return None

    chat_model_cache = getattr(orchestrator, "_ollama_chat_models_cache", None)
    installed_models = (
        set(chat_model_cache[1])
        if chat_model_cache
        else ollama_client.discover_installed_ollama_models(orchestrator)
    )
    if not installed_models:
        return None
    if target.backend == "ollama" and not ollama_client._ollama_model_matches(
        router_model, installed_models
    ):
        log_info(
            f"Ollama router '{router_model}' is not installed at Ollama endpoint; falling back."
        )
        return None

    available_candidates = list(
        dict.fromkeys(
            candidate
            for candidate in candidates
            if (
                not require_installed
                or ollama_client._ollama_model_matches(candidate, installed_models)
            )
            and not ollama_client._ollama_model_matches(candidate, {local_router})
        )
    )
    if not available_candidates:
        return None
    if len(available_candidates) == 1:
        return available_candidates
    if len(available_candidates) > 26:
        log_warning(
            "Decision routing supports at most 26 choices; using static local model order."
        )
        return None

    summary = (task_summary or f"Execution for role {role}").strip()[:120]
    cache = getattr(orchestrator, "_router_routing_cache", None)
    if cache is None:
        cache = orchestrator._router_routing_cache = {}
    task_id = orchestrator.state.get("active_task_id")
    cache_key = (url, router_model, role, task_id, summary, tuple(available_candidates))
    if cache_key in cache:
        cached = cache[cache_key]
        return list(cached) if cached is not None else None

    state_input = f"Role: {role}. Task: {summary}"
    try:
        criterion_chars = max(
            0, int(orchestrator.config.get("ollama_router_max_criterion_chars", 160))
        )
        max_payload_chars = max(
            1, int(orchestrator.config.get("ollama_router_max_payload_chars", 6000))
        )
    except (TypeError, ValueError):
        criterion_chars, max_payload_chars = 160, 6000

    payload = _build_router_payload(
        router_model,
        target.input_field,
        state_input,
        role,
        available_candidates,
        criteria,
        criterion_chars,
    )
    if _router_payload_too_long(payload, max_payload_chars):
        payload = _build_router_payload(
            router_model,
            target.input_field,
            state_input,
            role,
            available_candidates,
            criteria,
            60,
        )
    if _router_payload_too_long(payload, max_payload_chars):
        payload = _build_router_payload(
            router_model,
            target.input_field,
            state_input,
            role,
            available_candidates,
            criteria,
            0,
            False,
        )
    if _router_payload_too_long(payload, max_payload_chars):
        log_warning(
            "Ollama router request exceeds the configured payload character limit; using static candidate order."
        )
        cache[cache_key] = None
        return None

    timeout = orchestrator.config.get("ollama_router_timeout", 10)
    streak_key = _router_streak_key(url, router_model, timeout)
    if _router_is_off(orchestrator.state, streak_key):
        return None

    def cool_down(reason: str) -> None:
        _router_cooldowns[url] = time.monotonic() + ROUTER_COOLDOWN
        log_warning(
            f"{target.backend.title()} router failed ({reason}); cooling down for {ROUTER_COOLDOWN}s; "
            "using static candidate order."
        )

    try:
        response = _router_post(orchestrator, target, payload, timeout, role)
        if response.status_code != 200:
            if not _is_router_context_error(response):
                cool_down(f"HTTP {response.status_code}")
                return None
            retry_payload = _build_router_payload(
                router_model,
                target.input_field,
                state_input,
                role,
                available_candidates,
                criteria,
                0,
                False,
            )
            if _router_payload_too_long(retry_payload, max_payload_chars):
                cache[cache_key] = None
                return None
            response = _router_post(orchestrator, target, retry_payload, timeout, role)
            if response.status_code != 200:
                cool_down(f"HTTP {response.status_code}")
                return None
        ans = response.json().get("answers", {}).get("selected_model", {})
        choice = ans.get("choice")
        probabilities = ans.get("probabilities")
        confidence = ans.get("confidence")
        min_conf = float(orchestrator.config.get("ollama_router_min_confidence", 0.5))
        if not _valid_router_answer(
            choice, probabilities, confidence, available_candidates
        ):
            cool_down("invalid model probability distribution")
            return None
        ranked = sorted(
            available_candidates,
            key=lambda candidate: probabilities[candidate],
            reverse=True,
        )
        scores = ", ".join(
            f"{candidate}={probabilities[candidate]:.3f}" for candidate in ranked
        )
        qualifier = "low confidence; " if confidence < min_conf else ""
        log_info(
            f"Ollama router ranked {role} options ({qualifier}confidence {confidence:.2f}): {scores}"
        )
        orchestrator.state.pop("ollama_router_timeouts", None)
        cache[cache_key] = ranked
        return ranked
    except LocalResourceBusy:
        raise
    except Exception as exc:  # noqa: BLE001 - router failure falls back to static order; logged
        if isinstance(exc, requests.Timeout):
            _record_router_timeout(orchestrator, streak_key)
        cool_down(f"{type(exc).__name__}: {exc}")
        return None
