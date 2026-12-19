from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import NamedTuple

import requests

from orchestrator.core import ollama_endpoint
from orchestrator.core.local_resources import LocalResourceBusy, foreground_slot
from orchestrator.core.runlock import RunLockBusy

AGY_MODEL_ALIASES = {
    "gemini-3.5-flash": "auto:gemini-neon-medium",
    "gemini-3.1-pro": "Gemini 3.1 Pro (Low)",
    "gpt-oss-120b": "GPT-OSS 120B (Medium)",
    "gemini-3.8-flash-medium": "Gemini 3.8 Flash (Medium)",
}

_agy_models_cache = None
_router_cooldowns = {}
ROUTER_COOLDOWN = 30
ROUTER_MAX_CONSECUTIVE_TIMEOUTS = 3
_router_off_reported: set = set()
GEMINI_DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
_router_config_warned: set = set()


def _set_local_model_activity(orchestrator, activity):
    orchestrator._local_model_activity = activity
    if not getattr(orchestrator, "shows_local_model_activity", True):
        return  # `task`: the file belongs to the workflow it runs beside
    path = orchestrator.ai_dir / "local_model_activity.json"
    temporary = None
    try:
        if activity is None:
            path.unlink(missing_ok=True)
            return
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            json.dump(activity, handle)
        os.replace(temporary, path)
    except OSError:
        # Runtime display must never change the model request outcome.
        pass
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def ollama_post(orchestrator, url, *, json, timeout, role):
    resource_dir = orchestrator.config.get("ollama_resource_dir", "")
    wait = orchestrator.config.get("ollama_resource_wait_seconds", 60)
    if not isinstance(resource_dir, str):
        raise ValueError("ollama_resource_dir must be a string")
    if (
        type(wait) not in {int, float}
        or not math.isfinite(wait)
        or not 0 <= wait <= 300
    ):
        raise ValueError("ollama_resource_wait_seconds must be between 0 and 300")

    def activity(phase):
        _set_local_model_activity(
            orchestrator,
            {
                "phase": phase,
                "role": role,
                "model": json.get("model"),
                "started": time.monotonic(),
                "wait_seconds": wait,
                "pid": os.getpid(),
            },
        )

    lease = (
        foreground_slot(resource_dir, timeout=wait, on_wait=lambda: activity("waiting"))
        if resource_dir
        else nullcontext()
    )
    try:
        with lease:
            activity("running")
            if url.endswith("/api/chat"):
                orchestrator._ollama_chat_attempts = (
                    getattr(orchestrator, "_ollama_chat_attempts", 0) + 1
                )
            return ollama_endpoint.request(
                orchestrator, requests.post, url, json=json, timeout=timeout
            )
    finally:
        _set_local_model_activity(orchestrator, None)


def _parse_agy_catalog(output: str) -> tuple[str, ...]:
    names = []
    for line in output.splitlines():
        if not line.strip():
            continue
        name, separator, _ = line.partition("\t")
        if not separator or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", name):
            raise ValueError("invalid AGY catalog row")
        names.append(name)
    return tuple(names)


def resolve_agy_model(model: str) -> str:
    from orchestrator.core.cloud_routing import (
        CATALOG_TTL,
        ModelDiscoveryError,
        cloud_model_allowed,
        discover_cli_catalog,
    )

    if not model.startswith("auto:"):
        resolved = AGY_MODEL_ALIASES.get(model, model)
        if not cloud_model_allowed(resolved):
            raise RuntimeError(f"AGY model is prohibited or unresolved: {resolved!r}")
        return resolved

    global _agy_models_cache
    if (
        _agy_models_cache is None
        or time.monotonic() - _agy_models_cache[0] >= CATALOG_TTL
    ):
        models = discover_cli_catalog("agy", _parse_agy_catalog)
        _agy_models_cache = (time.monotonic(), models)
    if not _agy_models_cache[1]:
        raise ModelDiscoveryError("agy", "empty", "catalog contains no models")
    if not any(cloud_model_allowed(name) for name in _agy_models_cache[1]):
        raise ModelDiscoveryError(
            "agy", "policy_excluded", "all catalog models are prohibited"
        )

    family, effort = model.removeprefix("auto:").rsplit("-", 1)
    prefix, _, variant = family.partition("-")
    pattern = (
        re.compile(
            rf"^{re.escape(prefix)}-(\d+(?:\.\d+)*)-{re.escape(variant)}-{re.escape(effort)}$"
        )
        if prefix == "gemini"
        else re.compile(
            rf"^{re.escape(prefix)}-{re.escape(variant)}-(\d+(?:-\d+)*)-{re.escape(effort)}$"
        )
    )
    matches = (
        (tuple(map(int, re.split(r"[.-]", match.group(1)))), name)
        for name in _agy_models_cache[1]
        if cloud_model_allowed(name) and (match := pattern.fullmatch(name))
    )
    try:
        return max(matches)[1]
    except ValueError as exc:
        raise ModelDiscoveryError(
            "agy", "no_match", f"No AGY model available for {model}"
        ) from exc


def get_backend(orchestrator, role: str) -> str:
    if orchestrator.config.get("qa_local_only", False) and (
        role == "qa" or role.startswith("qa_")
    ):
        return "ollama"
    backends = orchestrator.config.get("backends", {})
    if role.startswith("developer_"):
        task_id = orchestrator.state.get("active_task_id")
        override = (
            orchestrator.state.get("task_backend_overrides", {}).get(task_id)
            if task_id
            else None
        )
        if override:
            return override
        if (
            "developer" in orchestrator.explicit_backends
            and role not in orchestrator.explicit_backends
        ):
            return backends.get("developer", "ollama")
        return backends.get(role, backends.get("developer", "ollama"))
    if role.startswith("qa_"):
        if (
            "qa" in orchestrator.explicit_backends
            and role not in orchestrator.explicit_backends
        ):
            return backends.get("qa", "ollama")
        return backends.get(role, backends.get("qa", "ollama"))
    return backends.get(role, "ollama")


def get_active_model_for_role(orchestrator, role: str, backend: str) -> str | None:
    if backend == "ollama":
        candidates = ollama_auto_candidates(orchestrator, role, force_refresh=True)
        if not candidates:
            return None
        ranked = route_ollama_model_with_router(
            orchestrator, role, candidates, f"Execution for role {role}"
        )
        ranked = [model for model in ranked or [] if model in candidates]
        return ranked[0] if ranked else candidates[0]

    expected_backend = orchestrator.config.get("role_model_backends", {}).get(role)
    if backend == expected_backend:
        role_tiers = orchestrator.config.get("role_model_tiers", {}).get(role, [])
        if role_tiers:
            return role_tiers[0]
        role_model = orchestrator.config.get("role_models", {}).get(role)
        if role_model:
            return role_model

    indices = orchestrator.state.setdefault("model_tier_indices", {})
    if role == "assistant" and "assistant" not in indices:
        idx = indices.setdefault(role, 1)
    else:
        idx = indices.setdefault(role, 0)

    tiers = orchestrator.config.get("model_tiers", {}).get(backend, [])
    if not tiers:
        return None

    if idx < len(tiers):
        return tiers[idx]
    return tiers[-1]


def _ollama_model_matches(candidate: str, installed: set[str]) -> bool:
    if candidate in installed:
        return True
    for model in installed:
        if model.startswith(f"{candidate}:") or candidate.startswith(f"{model}:"):
            return True
        if candidate.endswith(":latest") and model == candidate[:-7]:
            return True
        if model.endswith(":latest") and candidate == model[:-7]:
            return True
    return False


def discover_installed_ollama_models(
    orchestrator, force_refresh: bool = False
) -> set[str]:
    """Discover installed models from Ollama /api/tags endpoint without pulling or deleting."""
    from orchestrator.core.state import log_info

    try:
        base = ollama_endpoint.resolve(orchestrator)
    except requests.ConnectionError as exc:
        log_info(str(exc))
        return set()
    cached = getattr(orchestrator, "_installed_ollama_models_cache", None)
    if cached and not force_refresh and time.monotonic() - cached[0] < 60:
        return cached[1]

    url = f"{base}/api/tags"
    try:
        response = ollama_endpoint.request(
            orchestrator,
            requests.get,
            url,
            timeout=orchestrator.config.get("ollama_router_timeout", 5),
        )
        if response.status_code == 200:
            data = response.json()
            models = {m.get("name") for m in data.get("models", []) if m.get("name")}
            orchestrator._installed_ollama_models_cache = (time.monotonic(), models)
            return models
    except Exception as exc:  # noqa: BLE001 - discovery is best-effort; logged, falls back to cache
        log_info(f"Could not discover Ollama installed models at {url}: {exc}")

    if (
        cached
        and not force_refresh
        and orchestrator.config.get("ollama_url", "auto") != "auto"
    ):
        return cached[1]
    return set()


def _ollama_metadata(data: dict, capabilities: list) -> dict[str, object]:
    details = data.get("details", {})
    model_info = data.get("model_info", {})
    context_length = next(
        (value for key, value in model_info.items() if key.endswith(".context_length")),
        None,
    )
    return {
        key: value
        for key, value in {
            "family": details.get("family"),
            "parameter_size": details.get("parameter_size"),
            "quantization_level": details.get("quantization_level"),
            "context_length": context_length,
            "capabilities": sorted(capabilities),
            "thinking": data.get("thinking"),
        }.items()
        if value is not None
    }


def _configured_ollama_models(orchestrator) -> set[str]:
    """Model names the owner configured in any tier or role list."""
    config = orchestrator.config
    names: list[object] = [
        name for tier in config.get("role_model_tiers", {}).values() for name in tier
    ]
    names += config.get("model_tiers", {}).get("ollama", [])
    names += config.get("role_models", {}).values()
    return {
        name for name in names if isinstance(name, str) and name not in ("", "auto")
    }


def _pinned_model_names(names) -> list[str]:
    """Real model names in a tier list (drops "", "auto" and "auto:<selector>")."""
    return [
        name
        for name in names
        if isinstance(name, str)
        and name
        and name != "auto"
        and not name.startswith("auto:")
    ]


def ollama_allowed_models(orchestrator, role: str) -> list[str]:
    """Models an Ollama `auto` route may use for `role`; [] means no restriction.

    The role's own tiers win when its backend is ollama, otherwise the
    ollama backend tiers apply.
    """
    config = orchestrator.config
    if config.get("role_model_backends", {}).get(role) == "ollama":
        pinned = _pinned_model_names(config.get("role_model_tiers", {}).get(role, []))
        if pinned:
            return pinned
    return _pinned_model_names(config.get("model_tiers", {}).get("ollama", []))


def _any_name_matches(names, model: str) -> bool:
    return any(_ollama_model_matches(name, {model}) for name in names)


def ollama_auto_candidates(
    orchestrator, role: str, force_refresh: bool = False, *, images: bool = False
) -> list[str]:
    """Sorted installed chat models an Ollama `auto` route may choose for `role`.

    With `images`, models whose reported capabilities lack `vision` are dropped;
    models with unknown capabilities (no metadata) stay, since the owner may have
    configured them.
    """
    from orchestrator.core.state import log_warning

    allowed = ollama_allowed_models(orchestrator, role)
    if not allowed:
        models = discover_ollama_chat_models(orchestrator, force_refresh=force_refresh)
        candidates = sorted(models)
    else:
        models = discover_ollama_chat_models(orchestrator, force_refresh, only=allowed)
        candidates = sorted(m for m in models if _any_name_matches(allowed, m))
        if not candidates:
            missing = [
                n
                for n in allowed
                if not any(_ollama_model_matches(n, {m}) for m in models)
            ]
            log_warning(
                f"None of the configured Ollama models for {role} is installed "
                f"({', '.join(missing)}); no model outside the configured list will be used."
            )
    if images and candidates:
        sighted = [m for m in candidates if _may_see_images(models[m])]
        if not sighted:
            log_warning(
                f"No installed Ollama model allowed for {role} reports vision "
                "capability; image input needs a vision model, so local routes are skipped."
            )
        return sighted
    return candidates


def _may_see_images(meta) -> bool:
    """False only when `meta` lists capabilities and `vision` is not among them."""
    caps = meta.get("capabilities") if isinstance(meta, dict) else None
    return not isinstance(caps, list) or "vision" in caps


def _narrow_models(installed, only) -> set[str]:
    """`installed` limited to models matching a name in `only` (all when None)."""
    return {m for m in installed if only is None or _any_name_matches(only, m)}


def _fresh_chat_models(orchestrator, installed) -> dict | None:
    """The cached chat-model catalog if it still matches `installed`, else None.

    A cache entry is (time, all installed, catalog[, inspected scope]); without a
    scope the catalog covers every installed model.
    """
    cached = getattr(orchestrator, "_ollama_chat_models_cache", None)
    if (
        cached
        and (cached[3] if len(cached) > 3 else cached[1]) == frozenset(installed)
        and time.monotonic() - cached[0] < 60
    ):
        return cached[2]
    return None


def discover_ollama_chat_models(
    orchestrator, force_refresh: bool = False, *, only=None
) -> dict[str, dict[str, object]]:
    """Return installed models that Ollama reports as supporting completion.

    `only` limits discovery (and /api/show inspection) to installed models
    matching one of those names.

    A configured model whose inspection fails (slow cold start, connection error)
    stays a candidate and the result is not cached, so a later call retries.
    """
    from orchestrator.core.state import log_info, log_warning

    all_installed = discover_installed_ollama_models(orchestrator, force_refresh)
    installed = _narrow_models(all_installed, only)
    if not installed:
        return {}

    fresh = _fresh_chat_models(orchestrator, installed)
    if fresh is not None:
        return fresh

    router_model = orchestrator.config.get("ollama_router_model", "d3:4b")
    base = ollama_endpoint.resolve(orchestrator)
    url = f"{base}/api/show"
    configured = _configured_ollama_models(orchestrator)
    chat_models = {}
    uncertain = False
    for model in sorted(installed):
        if _ollama_model_matches(router_model, {model}):
            continue
        try:
            response = ollama_endpoint.request(
                orchestrator,
                requests.post,
                url,
                json={"model": model},
                timeout=orchestrator.config.get("ollama_inspect_timeout", 120),
            )
            if (
                orchestrator.config.get("ollama_url", "auto") == "auto"
                and getattr(orchestrator, "_resolved_ollama_url", None) != base
            ):
                return {}
            if response.status_code != 200:
                continue
            data = response.json()
            capabilities = data.get("capabilities", [])
            if "completion" not in capabilities:
                continue
            chat_models[model] = _ollama_metadata(data, capabilities)
        except Exception as exc:  # noqa: BLE001 - per-model inspection is best-effort and logged
            log_info(f"Could not inspect Ollama model '{model}': {exc}")
            # A failed request invalidates the resolved URL (None); only a different
            # resolved endpoint means the catalog belongs to another server.
            resolved = getattr(orchestrator, "_resolved_ollama_url", None)
            if (
                orchestrator.config.get("ollama_url", "auto") == "auto"
                and resolved is not None
                and resolved != base
            ):
                return {}
            uncertain = True
            if any(_ollama_model_matches(name, {model}) for name in configured):
                chat_models[model] = {}
                log_warning(
                    f"Could not confirm capabilities of configured Ollama model "
                    f"'{model}' ({exc}); keeping it as a candidate."
                )

    if uncertain:
        vars(orchestrator).pop("_ollama_chat_models_cache", None)
    else:
        orchestrator._ollama_chat_models_cache = (
            time.monotonic(),
            frozenset(all_installed),
            chat_models,
            frozenset(installed),
        )
    return chat_models


def _router_streak_key(url: str, router_model: str, timeout) -> list:
    return [url, router_model, timeout]


def router_timeout_streak(state: dict, key: list | None = None) -> int:
    """Stored consecutive router timeouts; 0 for another key or a corrupt value."""
    record = state.get("ollama_router_timeouts")
    if not isinstance(record, dict) or (key is not None and record.get("key") != key):
        return 0
    count = record.get("count")
    return count if type(count) is int and count >= 0 else 0


def _router_is_off(state: dict, key: list) -> bool:
    """Whether the streak reached the limit; say so once per process."""
    from orchestrator.core.state import log_info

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


def _record_router_timeout(orchestrator, key: list) -> None:
    from orchestrator.core.state import log_warning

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
    headers: dict
    input_field: str


def _warn_router_config_once(message: str) -> None:
    from orchestrator.core.state import log_warning

    if message not in _router_config_warned:
        _router_config_warned.add(message)
        log_warning(message)


def _router_target(orchestrator) -> RouterTarget | None:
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


def _router_post(orchestrator, target: RouterTarget, payload: dict, timeout, role):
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
    return ollama_post(
        orchestrator, target.url, json=payload, timeout=timeout, role=role
    )


def _valid_router_answer(choice, probabilities, confidence, candidates) -> bool:
    def valid_probability(value):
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


def route_ollama_model_with_router(
    orchestrator,
    role: str,
    candidates: list[str],
    task_summary: str | None = None,
    *,
    criteria: dict[str, str | None] | None = None,
    require_installed: bool = True,
) -> list[str] | None:
    """Rank runtime candidates using the configured router's choice probabilities."""
    from orchestrator.core.state import log_info, log_warning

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
        else discover_installed_ollama_models(orchestrator)
    )
    if not installed_models:
        return None

    if target.backend == "ollama" and not _ollama_model_matches(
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
                or _ollama_model_matches(candidate, installed_models)
            )
            and not _ollama_model_matches(candidate, {local_router})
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

    def make_payload(criteria_chars: int, include_descriptions: bool = True) -> dict:
        question = {
            "type": "choice",
            "instructions": f"Select the best model for the role '{role}'.",
        }
        question["criteria"] = {
            candidate: (
                " ".join(criteria[candidate].split())[:criteria_chars]
                if include_descriptions
                and criteria
                and isinstance(criteria.get(candidate), str)
                else None
            )
            for candidate in available_candidates
        }
        return {
            "model": router_model,
            target.input_field: state_input,
            "questions": {"selected_model": question},
        }

    def too_long(body: dict) -> bool:
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        return len(encoded) > max_payload_chars

    payload = make_payload(criterion_chars)
    if too_long(payload):
        payload = make_payload(60)
    if too_long(payload):
        payload = make_payload(0, include_descriptions=False)
    if too_long(payload):
        log_warning(
            "Ollama router request exceeds the configured payload character limit; using static candidate order."
        )
        cache[cache_key] = None
        return None

    timeout = orchestrator.config.get("ollama_router_timeout", 10)
    streak_key = _router_streak_key(url, router_model, timeout)
    if _router_is_off(orchestrator.state, streak_key):
        return None

    def response_detail(result) -> str:
        detail = getattr(result, "text", "")
        return " ".join(detail.split())[:300] if isinstance(detail, str) else ""

    def is_context_error(result) -> bool:
        return result.status_code == 400 and bool(
            re.search(r"context|length|token|too\s+long", response_detail(result), re.I)
        )

    def cool_down(reason: str) -> None:
        _router_cooldowns[url] = time.monotonic() + ROUTER_COOLDOWN
        log_warning(
            f"{target.backend.title()} router failed ({reason}); cooling down for {ROUTER_COOLDOWN}s; "
            "using static candidate order."
        )

    try:
        response = _router_post(orchestrator, target, payload, timeout, role)
        if response.status_code != 200:
            if is_context_error(response):
                retry_payload = make_payload(0, include_descriptions=False)
                if too_long(retry_payload):
                    cache[cache_key] = None
                    return None
                response = _router_post(
                    orchestrator, target, retry_payload, timeout, role
                )
                if response.status_code != 200:
                    cool_down(f"HTTP {response.status_code}")
                    return None
            else:
                cool_down(f"HTTP {response.status_code}")
                return None
        data = response.json()
        ans = data.get("answers", {}).get("selected_model", {})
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


class InputContextExceeded(RuntimeError):
    """This request exceeds context capacity; the model remains available."""


def ollama_request_options(orchestrator, model, messages):
    """Use discovered controls and bound context allocation by the host budget."""
    catalog = getattr(orchestrator, "_ollama_chat_models_cache", None)
    metadata = (
        next(
            (
                value
                for name, value in catalog[2].items()
                if _ollama_model_matches(model, {name})
            ),
            {},
        )
        if catalog
        else {}
    )
    budget = int(orchestrator.config.get("ollama_num_ctx", 32768))
    output = int(orchestrator.config.get("ollama_num_predict", 8192))
    if budget <= 0 or output <= 0:
        raise ValueError("ollama_num_ctx and ollama_num_predict must be positive")
    context = metadata.get("context_length")
    if isinstance(context, int) and not isinstance(context, bool) and context > 0:
        budget = min(budget, context)
    # Approximate text tokens; image token costs remain model-dependent.
    estimated_input = (
        sum(len(m["content"].encode("utf-8")) for m in messages) + 2
    ) // 3 + 512
    if estimated_input >= budget:
        raise InputContextExceeded(
            f"Estimated Ollama input ({estimated_input} tokens) exceeds context budget ({budget}); shorten the task or raise ollama_num_ctx within hardware limits."
        )
    output = min(output, budget - estimated_input)
    needed = estimated_input + output
    options = {
        "num_ctx": min(budget, max(4096, ((needed + 1023) // 1024) * 1024)),
        "num_predict": output,
    }
    requested = orchestrator.config.get("ollama_think", "high")
    controls = metadata.get("thinking") or {}
    values = controls.get("values", []) if isinstance(controls, dict) else []
    think = None
    if requested is not None and values:
        if any(
            type(requested) is type(value) and requested == value for value in values
        ):
            think = requested
        elif all(isinstance(value, bool) for value in values):
            enabled = bool(requested)
            think = enabled if enabled in values else controls.get("default")
        else:
            think = controls.get("default")
        if not any(type(think) is type(value) and think == value for value in values):
            think = None
    return options, think


def call_ollama(
    orchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
    image_paths: list[str] | None = None,
    response_schema: dict | None = None,
) -> str:
    from orchestrator.core.state import log_error, log_info

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})

    model = model or orchestrator.get_active_model_for_role(role, "ollama")
    if not model:
        raise RuntimeError("No installed Ollama chat-capable model is available.")
    router_model = orchestrator.config.get("ollama_router_model", "d3:4b")
    if "tev1" in model.lower() or _ollama_model_matches(model, {router_model}):
        raise RuntimeError(
            f"Model '{model}' is restricted to decision routing via /v1/systemone and cannot be used as task executor."
        )
    from orchestrator.core import gpt

    if role.startswith("developer") and gpt.is_gpt_oss(model):
        return gpt.call(orchestrator, prompt, system_prompt, role, model, image_paths)
    log_info(f"Ollama calling model: {model}")
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
        "keep_alive": orchestrator.config.get("ollama_keep_alive", 0),
    }
    payload["options"], think = ollama_request_options(orchestrator, model, messages)
    if response_schema is not None:
        payload["format"] = response_schema
    no_think_models = getattr(orchestrator, "_ollama_no_think_models", set())
    if think is not None and model not in no_think_models:
        payload["think"] = think
    if image_paths:
        payload["messages"][-1]["images"] = [
            base64.b64encode(Path(path).read_bytes()).decode() for path in image_paths
        ]

    url = orchestrator.config.get("ollama_url", "auto")
    try:
        url = f"{ollama_endpoint.resolve(orchestrator)}/api/chat"
        timeout = orchestrator.config.get("ollama_timeout", 1800)
        response = ollama_post(
            orchestrator, url, json=payload, timeout=timeout, role=role
        )
        if (
            "think" in payload
            and response.status_code == 400
            and "think" in str(response.text).lower()
        ):
            log_info(
                f"Ollama returned HTTP 400 with think={think} for {model}; retrying without the think parameter."
            )
            no_think_models.add(model)
            orchestrator._ollama_no_think_models = no_think_models
            retry_payload = dict(payload)
            retry_payload.pop("think")
            response = ollama_post(
                orchestrator, url, json=retry_payload, timeout=timeout, role=role
            )
        response.raise_for_status()
        return response.json()["message"]["content"]
    except requests.exceptions.RequestException as e:
        error_response = getattr(e, "response", None)
        detail = ""
        if error_response is not None and error_response.status_code == 400:
            detail = f": {error_response.text.strip()[:500]}"
        log_error(f"Failed to communicate with Ollama at {url}: {e}{detail}")
        raise RuntimeError(f"Ollama connection failed: {e}{detail}") from e


def call_codex(
    orchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
) -> str:
    from orchestrator.core.cloud_routing import (
        codex_model_allowed_for_role,
        select_codex_model,
    )
    from orchestrator.core.state import log_info

    full_prompt = ""
    if system_prompt:
        full_prompt += f"System Instructions:\n{system_prompt}\n\n"
    full_prompt += prompt

    cmd = [
        "codex",
        "exec",
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
    ]

    model = model or orchestrator.get_active_model_for_role(role, "codex")
    if (
        role.startswith("developer")
        and model
        and model != "auto"
        and not codex_model_allowed_for_role(role, model)
    ):
        if role in {"developer_senior", "developer_middle"}:
            raise RuntimeError("Developer Codex route requires a Luna or Sol model")
        raise RuntimeError("Developer Codex route requires a Luna model")
    effort = orchestrator.config.get("reasoning_effort", {}).get(role)
    if not model or model == "auto":
        model, effort = select_codex_model(orchestrator, role, prompt)
    if not codex_model_allowed_for_role(role, model):
        raise RuntimeError(f"Codex model is prohibited or unresolved: {model!r}")
    orchestrator._resolved_cloud_model = model
    if model and model != "auto":
        cmd.extend(["-m", model])
    if effort:
        cmd.extend(["-c", f"model_reasoning_effort={effort!r}"])
    cmd.append("-")

    log_info(f"Running Codex: {' '.join(cmd)}")
    # An unnamed file per call: `task` runs beside a locked workflow, so a fixed
    # path under ai_dir could be rewritten under another call's stdin (PR #224).
    with tempfile.TemporaryFile("w+", encoding="utf-8") as pf:
        pf.write(full_prompt)
        pf.seek(0)
        result = run_model_cli(
            cmd,
            cwd=orchestrator.agent_workspace(),
            stdin=pf,
            timeout=1800,
            orchestrator=orchestrator,
        )

    if result.returncode != 0:
        raise RuntimeError(
            f"Codex failed with code {result.returncode}:\n{result.stderr}"
        )
    return result.stdout


def agy_contract_error(orchestrator, message: str, output: str):
    from orchestrator.core.state import ResponseContractError

    try:
        directory = orchestrator.ai_dir / "diagnostics"
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="agy-contract-",
            suffix=".json",
            dir=directory,
            delete=False,
        ) as diagnostic:
            json.dump(
                {"error": message, "output": output}, diagnostic, ensure_ascii=False
            )
            message += f" Diagnostic saved to {diagnostic.name}"
    except OSError as error:
        message += f" Could not save diagnostic: {error}"
    return ResponseContractError(message)


def agy_json_response(response: str) -> str:
    decoder = json.JSONDecoder()
    remaining = response.strip()
    if not remaining:
        raise ValueError("SUCCESS with an empty final response")
    value, end = decoder.raw_decode(remaining)
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    remaining = remaining[end:].strip()
    # AGY can concatenate the planner JSON and the identical finish-tool result.
    while remaining:
        repeated, end = decoder.raw_decode(remaining)
        if (
            json.dumps(repeated, sort_keys=True, ensure_ascii=False, allow_nan=False)
            != canonical
        ):
            raise ValueError("Conflicting JSON values in AGY final response")
        remaining = remaining[end:].strip()
    return canonical


def run_agy_stream(cmd, **kwargs):
    return run_model_cli(cmd, stream_result=True, **kwargs)


def _stream_result_complete(output: str) -> bool:
    """Whether the partial stream already holds a complete final result record."""
    # Only newline-terminated protocol records are complete.
    for line in output.split("\n")[:-1]:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(event, dict)
            and event.get("event") == "result"
            and isinstance(event.get("result"), dict)
            and isinstance(event["result"].get("status"), str)
        ):
            return True
    return False


def _feed_stdin(process, text, stop):
    """Write the whole prompt and close stdin from a thread.

    communicate() only writes input passed on its first call, so a prompt larger
    than the pipe buffer was cut off when the 1 s poll timed out (issue #48).
    """
    if process.stdin is None:
        return
    # Encode in the caller's thread: an encoding error must reach the caller, not
    # leave the CLI running on an empty prompt. Strict on purpose: only CLI output is
    # decoded leniently; a lossy prompt must never reach the CLI.
    try:
        data = text.encode(process.stdin.encoding) if text else b""
    except UnicodeError:
        stop()  # never let the CLI run on a missing or partial prompt
        raise
    pipe, process.stdin = process.stdin, None  # keep communicate() from closing it

    def write():
        try:
            if data:
                pipe.buffer.write(data)
            pipe.close()
        except (
            OSError
        ):  # BrokenPipeError: the CLI exited; its exit code and stderr report why
            with suppress(OSError):
                pipe.close()

    threading.Thread(target=write, daemon=True).start()


def run_model_cli(
    cmd,
    *,
    input=None,
    stdin=None,
    cwd,
    timeout=1800,
    exit_grace=5,
    stream_result=False,
    orchestrator=None,
    env: dict | None = None,
):
    """Bound CLI shutdown after a complete result, without accepting partial output."""
    from orchestrator.core.state import log_warning

    if orchestrator is not None:
        orchestrator.check_model_cancellation()
    process = subprocess.Popen(
        cmd,
        cwd=cwd,
        env={**os.environ, **env} if env else None,
        stdin=stdin if stdin is not None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        errors="replace",  # text mode; bad bytes become U+FFFD
        start_new_session=os.name == "posix",
    )

    def stop():
        # MCP children can keep output pipes open after the CLI exits.
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif process.poll() is None:
            process.kill()
        process.wait(timeout=5)

    deadline = time.monotonic() + timeout
    finished_at = None
    if orchestrator is not None:
        orchestrator._active_model_call = True
    try:
        _feed_stdin(process, input, stop)
        while True:
            if orchestrator is not None:
                orchestrator.check_model_cancellation()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            try:
                stdout, stderr = process.communicate(timeout=min(1, remaining))
                if orchestrator is not None:
                    orchestrator.check_model_cancellation()
                return subprocess.CompletedProcess(
                    cmd, process.returncode, stdout, stderr
                )
            except subprocess.TimeoutExpired as error:
                output = error.output or b""
                if isinstance(output, bytes):
                    output = output.decode("utf-8", errors="replace")
                if (
                    stream_result
                    and finished_at is None
                    and _stream_result_complete(output)
                ):
                    finished_at = time.monotonic()
                if (
                    finished_at is not None
                    and time.monotonic() - finished_at >= exit_grace
                ):
                    returncode = process.poll()
                    stop()
                    stdout, stderr = process.communicate(timeout=5)
                    log_warning(
                        "AGY sent its final result but did not close; cleaned up its process group."
                    )
                    # The caller still validates status, payload and task contract.
                    return subprocess.CompletedProcess(
                        cmd, returncode or 0, stdout, stderr
                    )
    finally:
        if orchestrator is not None:
            orchestrator._active_model_call = False
        stop()
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


AGY_NO_COMMANDS_INSTRUCTION = (
    "\n\nDo not run commands, inspect the filesystem, create artifacts, or request "
    "interactive confirmation; the project context you need is supplied in this request."
)
AGY_SCHEMA_INSTRUCTION = (
    "\n\nThis is a structured-response stage. Use only the context supplied in this "
    "request. The AGY finish tool is permitted and must be used to submit the final "
    "JSON matching the supplied schema. Do not use other tools."
)


@contextmanager
def agy_task_policy(orchestrator, role: str, mode: str, structured: bool):
    """Write this call's task policy for the multi-agents-guard agy plugin."""
    policy = {
        "version": 1,
        "role": role,
        "stage": orchestrator.state.get("state"),
        "mode": mode,
        "structured_response": structured,
        "allow_commands": False,
        "workspace": str(orchestrator.agent_workspace().resolve()),
        # Empty because every agy stage today must return FILE_START blocks or
        # JSON rather than edit files.
        "writable_paths": [],
    }
    directory = orchestrator.ai_dir / "agy-policy"
    # No OSError handling: a call that cannot state its policy must not run.
    directory.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="policy-",
        suffix=".json",
        dir=directory,
        delete=False,
    )
    path = Path(handle.name)
    try:
        with handle:
            json.dump(policy, handle)
        yield path
    finally:
        path.unlink(missing_ok=True)


def _agy_final_response(orchestrator, result, response_schema) -> str:
    from orchestrator.core.state import ResponseContractError

    if result.returncode != 0:
        raise RuntimeError(
            f"agy CLI failed with code {result.returncode}:\n{result.stderr}"
        )
    for line in reversed(result.stdout.splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("event") == "result":
            final = event.get("result", {})
            if isinstance(final, dict) and final.get("status") == "SUCCESS":
                if response_schema is not None:
                    try:
                        if "structured_output" in final:
                            structured = final["structured_output"]
                            if isinstance(structured, str):
                                structured = json.loads(structured)
                            return json.dumps(
                                structured, ensure_ascii=False, allow_nan=False
                            )
                        return agy_json_response(final.get("response", ""))
                    except (TypeError, ValueError, AttributeError) as error:
                        raise agy_contract_error(
                            orchestrator,
                            f"agy CLI output contract failed: {error}",
                            result.stdout,
                        ) from error
                if isinstance(final.get("response"), str):
                    if not final["response"].strip():
                        raise ResponseContractError(
                            "agy CLI output contract failed: SUCCESS with an empty final response. "
                            "Inspect the AGY CLI log for denied tool confirmations or an interrupted turn."
                        )
                    return final["response"]
            raise RuntimeError(f"agy CLI returned unsuccessful result: {final}")
    raise RuntimeError("agy CLI returned no result event")


def call_agy(
    orchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
    response_schema: dict | None = None,
) -> str:
    from orchestrator.core.cloud_routing import cloud_model_allowed
    from orchestrator.core.state import log_info

    full_prompt = ""
    if system_prompt:
        full_prompt += f"System Instructions:\n{system_prompt}\n\n"
    full_prompt += prompt

    mode = (
        "accept-edits"
        if orchestrator.state.get("state") == "IMPLEMENTING"
        and role.startswith("developer")
        else "plan"
    )
    if mode == "accept-edits":
        orchestrator.prepare_implementation()
        full_prompt += (
            "\n\nDo not edit files directly or use workspace tools. "
            "Return only the machine-readable file blocks required by the task."
        )
    if mode == "plan" or response_schema is not None:
        full_prompt += AGY_NO_COMMANDS_INSTRUCTION
    if response_schema is not None:
        full_prompt += AGY_SCHEMA_INSTRUCTION

    cmd = ["agy", "--sandbox", "--mode", mode]
    model = model or orchestrator.get_active_model_for_role(role, "agy")
    if model and model.startswith("auto:"):
        from orchestrator.core.cloud_routing import select_agy_model

        model = select_agy_model(orchestrator, role, prompt, model)
    if model:
        model = resolve_agy_model(model)
    if not cloud_model_allowed(model):
        raise RuntimeError(f"AGY model is prohibited or unresolved: {model!r}")
    orchestrator._resolved_cloud_model = model
    if model:
        cmd.extend(["--model", model])
    if response_schema is not None:
        cmd.extend(["--json-schema", json.dumps(response_schema, ensure_ascii=False)])
    cmd.extend(["--input-format", "stream-json", "--output-format", "stream-json"])

    display_cmd = list(cmd)
    if response_schema is not None:
        display_cmd[display_cmd.index("--json-schema") + 1] = "<schema>"
    log_info(f"Running agy: {' '.join(display_cmd)} ...")
    structured = response_schema is not None
    with agy_task_policy(orchestrator, role, mode, structured) as policy:
        result = run_agy_stream(
            cmd,
            orchestrator=orchestrator,
            cwd=orchestrator.agent_workspace(),
            env={"MULTI_AGENTS_POLICY": str(policy)},
            input=json.dumps(
                {"event": "user", "message": {"content": full_prompt}},
                ensure_ascii=False,
            )
            + "\n",
            timeout=1800,
        )
    return _agy_final_response(orchestrator, result, response_schema)


def token_fallback_model(orchestrator, role: str, error: Exception) -> str | None:
    from orchestrator.core.cloud_routing import ModelDiscoveryError, cloud_model_allowed
    from orchestrator.core.state import log_warning

    if isinstance(error, ModelDiscoveryError):
        return None

    message = str(error).lower()
    if not quota_exhausted(error) and not any(
        marker in message
        for marker in (
            "token limit",
            "context length",
            "maximum context",
            "too many tokens",
        )
    ):
        return None
    tiers = orchestrator.config.get("role_model_tiers", {}).get(role, [])
    if len(tiers) < 2:
        return None
    for model in tiers[1:]:
        if model != "auto" and not cloud_model_allowed(model.removeprefix("auto:")):
            continue
        log_warning(f"[!] Retrying {role} with {model} after capacity failure.")
        return model
    return None


# 429 as a standalone status code, not inside paths, file names, IDs or numbers (#37).
_STANDALONE_429 = re.compile(r"(?<![\w./\\-])429(?![\w/\\-]|\.\w)")


def quota_exhausted(error: Exception) -> bool:
    from orchestrator.core.cloud_routing import ModelDiscoveryError
    from orchestrator.core.state import ResponseContractError

    if isinstance(error, (ModelDiscoveryError, ResponseContractError)):
        return False
    message = str(error).lower()
    markers = (
        "quota",
        "rate limit",
        "rate_limit",
        "too many requests",
        "insufficient credit",
        "insufficient funds",
        "usage limit",
        "token budget",
        "spending-limit",
        "personal-team-blocked",
    )
    return any(marker in message for marker in markers) or bool(
        _STANDALONE_429.search(message)
    )


def backend_available(orchestrator, backend: str) -> bool:
    exhausted = orchestrator.state.setdefault("quota_exhausted_backends", {})
    until = exhausted.get(backend)
    if until is None:
        return True
    if (
        isinstance(until, (int, float))
        and not isinstance(until, bool)
        and until > time.time()
    ):
        return False
    exhausted.pop(backend, None)
    prefix = f"{backend}/"
    orchestrator.state["failed_model_routes"] = [
        route
        for route in orchestrator.state.get("failed_model_routes", [])
        if not route.startswith(prefix)
    ]
    for routes in orchestrator.state.get("task_failed_model_routes", {}).values():
        routes[:] = [route for route in routes if not route.startswith(prefix)]
    try:
        orchestrator.save_state()
    except RuntimeError as error:
        # An unlocked reader (`orchestrator.py roster`) while a run holds the lock:
        # the answer above stands, and the run that owns state.json clears its own copy.
        if not isinstance(error.__cause__, RunLockBusy):
            raise
    return True


def mark_backend_quota_exhausted(orchestrator, backend: str) -> None:
    from orchestrator.core.state import log_warning

    orchestrator.state.setdefault("quota_exhausted_backends", {})[backend] = (
        time.time() + 300
    )
    orchestrator.save_state()
    log_warning(f"{backend} quota exhausted; retrying after 5 minutes.")


QUOTA_EXHAUSTED_THRESHOLD_PCT = 95

# Interactive-mode-only quota/usage commands, discovered per-CLI since none of
# these expose a headless flag for it.
VENDOR_QUOTA_PROBES = {
    "codex": {"command": "/status"},
    "agy": {"command": "/credits"},
}


def _tmux_pane(session: str) -> str | None:
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", session, "-p"],
            check=True,
            timeout=5,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return result.stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _tmux_wait_stable(
    session: str, timeout: float = 15.0, interval: float = 0.6
) -> str | None:
    """Poll the pane until its content stops changing for two consecutive polls
    (the CLI finished rendering/loading), or `timeout` elapses. Generic across
    vendors, so we don't need a hand-tuned fixed sleep per CLI."""
    last, stable = None, 0
    deadline = time.time() + timeout
    while time.time() < deadline:
        pane = _tmux_pane(session)
        if pane is None:
            return None
        if pane == last:
            stable += 1
            if stable >= 2:
                return pane
        else:
            stable = 0
        last = pane
        time.sleep(interval)
    return last


def _tmux_kill_session(session: str) -> None:
    """Best-effort cleanup of a scratch tmux session; a failure is logged so a leftover session stays visible."""
    from orchestrator.core.state import log_warning

    try:
        subprocess.run(
            ["tmux", "kill-session", "-t", session],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log_warning(
            f"Could not kill tmux session {session} after the quota probe: {exc}"
        )


def _probe_vendor_quota_pane(
    binary: str,
    command: str,
    trust_prompt: str | None = None,
    dismiss: tuple[str, str] | None = None,
) -> str | None:
    """Launch `binary` in a scratch tmux session, drive it to the quota/usage
    screen via `command`, and return the captured pane text (or None if the
    session/tmux itself failed at any step). Best-effort only: a launch that
    times out, a CLI that isn't installed, or missing tmux all fail safe."""
    if shutil.which("tmux") is None:
        return None
    session = f"quota_check_{uuid.uuid4().hex[:8]}"
    try:
        subprocess.run(
            [
                "tmux",
                "new-session",
                "-d",
                "-s",
                session,
                "-x",
                "200",
                "-y",
                "50",
                binary,
            ],
            check=True,
            timeout=10,
        )
        pane = _tmux_wait_stable(session)
        if pane is None:
            return None
        if trust_prompt and re.search(trust_prompt, pane):
            subprocess.run(
                ["tmux", "send-keys", "-t", session, "y"], check=True, timeout=5
            )
            pane = _tmux_wait_stable(session)
            if pane is None:
                return None
        if dismiss and re.search(dismiss[0], pane):
            subprocess.run(
                ["tmux", "send-keys", "-t", session, dismiss[1]], check=True, timeout=5
            )
            pane = _tmux_wait_stable(session)
            if pane is None:
                return None
        subprocess.run(
            ["tmux", "send-keys", "-t", session, command], check=True, timeout=5
        )
        time.sleep(
            0.5
        )  # let the CLI register the slash-command before Enter, or it can land as a no-op
        subprocess.run(
            ["tmux", "send-keys", "-t", session, "Enter"], check=True, timeout=5
        )
        time.sleep(
            1.5
        )  # skip past the blank screen-clear frame some CLIs render before the usage screen
        return _tmux_wait_stable(session, timeout=8.0)
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        _tmux_kill_session(session)


def parse_vendor_quota_pct(backend: str, pane: str) -> int | None:
    """Extract a 0-100 'how exhausted is this vendor' number from a captured
    quota-screen pane. Returns None when the format isn't recognized (unknown,
    not exhausted) rather than guessing."""
    if backend == "codex":
        m = re.search(r"Current week[^\n]*[\s\S]{0,80}?(\d{1,3})%\s*used", pane)
        if m:
            return int(m.group(1))
        m = re.search(r"weekly[^\n]{0,40}?(\d{1,3})%", pane, re.IGNORECASE)
        return int(m.group(1)) if m else None
    if backend == "agy":
        if re.search(r"not enabled", pane, re.IGNORECASE):
            return None
        if re.search(r"insufficient|no credits|exhausted", pane, re.IGNORECASE):
            return 100
        m = re.search(r"Remaining AI Credits:\s*([\d,]+)", pane)
        if m:
            return 100 if int(m.group(1).replace(",", "")) == 0 else 0
        return None
    return None


def check_vendor_quota(orchestrator, backend: str) -> bool | None:
    """Proactively probe `backend`'s CLI for remaining quota via its
    interactive-only /usage-style command, run inside a scratch tmux session.

    Returns False if the vendor looks exhausted (skip hiring it), True if it
    looks fine, or None if unknown (probe failed, format not recognized, or
    the check is disabled) -- unknown is treated as available, since the
    reactive quota_exhausted() detection during the real call is the actual
    safety net; this is only a best-effort head start."""
    from orchestrator.core.state import log_info, log_warning

    if not orchestrator.config.get("vendor_quota_check_enabled", False):
        return None
    probe = VENDOR_QUOTA_PROBES.get(backend)
    if probe is None:
        return None
    binary = shutil.which(backend)
    if binary is None:
        return None

    pane = _probe_vendor_quota_pane(
        binary,
        probe["command"],
        trust_prompt=probe.get("trust_prompt"),
        dismiss=probe.get("dismiss"),
    )
    if pane is None:
        log_info(
            f"Could not check {backend}'s live quota (probe failed); assuming available."
        )
        return None
    pct = parse_vendor_quota_pct(backend, pane)
    if pct is None:
        log_info(f"Could not parse {backend}'s quota screen; assuming available.")
        return None

    threshold = orchestrator.config.get(
        "vendor_quota_check_threshold_pct", QUOTA_EXHAUSTED_THRESHOLD_PCT
    )
    available = pct < threshold
    if not available:
        log_warning(
            f"[!] {backend} is at {pct}% of its usage limit; treating as exhausted for hiring."
        )
    return available


def _effective_developer_role(orchestrator, role: str) -> str:
    task_id = orchestrator.state.get("active_task_id")
    if task_id:
        promotions = orchestrator.state.get("task_developer_promotions", {}).get(
            task_id, {}
        )
    else:
        promotions = orchestrator.state.get("developer_promotions", {})
    return promotions.get(role, role)


NEXT_DEVELOPER_ROLE = {
    "developer_junior": "developer_middle",
    "developer_middle": "developer_senior",
}


def escalate_developer_backend(orchestrator) -> None:
    from orchestrator.core import scoring
    from orchestrator.core.state import log_warning

    role = orchestrator.state.get("last_developer_role", "developer_senior")
    task_id = orchestrator.state.get("active_task_id")
    if task_id:
        promotions = orchestrator.state.setdefault(
            "task_developer_promotions", {}
        ).setdefault(task_id, {})
    else:
        promotions = orchestrator.state.setdefault("developer_promotions", {})
    effective_role = _effective_developer_role(orchestrator, role)
    effective_level = effective_role.rsplit("_", 1)[-1]
    effective_backend = orchestrator.delivered_backend(
        effective_role, get_backend(orchestrator, effective_role)
    )
    scoring.record_worker_event(
        orchestrator, "rd", effective_level, effective_backend, effective_role, -1.5
    )
    promoted_role = NEXT_DEVELOPER_ROLE.get(effective_role)
    if not promoted_role:
        log_warning("[!] Already at the highest Developer model tier.")
        return

    promotions[role] = promoted_role
    orchestrator.save_state()
    scope = f"task {task_id}" if task_id else "this run"
    log_warning(f"[!] Promoted {role} to {promoted_role} for {scope}.")


def _hireable_vendor(orchestrator, role: str, backend: str) -> bool:
    """A vendor can take over only through a route the role already has (the
    override only reorders routes) and only when its backend is not cooling down."""
    routes = orchestrator.config.get("role_model_routes", {}).get(role, [])
    return (
        backend != "ollama"
        and any(route and route[0] == backend for route in routes)
        and backend_available(orchestrator, backend)
    )


def maybe_hire_vendor(orchestrator, task: dict) -> str | None:
    """Deterministic firefighting: when internal staff is struggling on a task,
    hand it to the best-rated available vendor from backend_escalation_path.

    Trigger: one retry left before human review, staff trust weight has dropped
    below 0.5, or Ollama itself is unreachable. Returns the hired backend name,
    or None if nothing fired (staff keeps the task).
    """
    from orchestrator.core import scoring
    from orchestrator.core.state import log_warning

    role = orchestrator.state.get("last_developer_role", "developer_senior")
    effective_role = _effective_developer_role(orchestrator, role)
    if get_backend(orchestrator, effective_role) != "ollama":
        return None

    level = effective_role.rsplit("_", 1)[-1]
    max_revisions = orchestrator.config.get("max_revisions", 2)
    revisions = int(task.get("revisions", 0))
    weight = scoring.get_weight(orchestrator.config, "rd", level)
    ollama_down = not orchestrator.state.get("ollama_reachable", True)
    if not (revisions >= max(0, max_revisions - 1) or weight < 0.5 or ollama_down):
        return None

    task_id = task.get("id")
    failed_routes = orchestrator.state.get("task_failed_model_routes", {}).get(
        task_id, []
    )
    candidates = []
    for candidate_backend in orchestrator.config.get("backend_escalation_path", []):
        if not _hireable_vendor(orchestrator, effective_role, candidate_backend):
            continue
        model = get_active_model_for_role(
            orchestrator, effective_role, candidate_backend
        )
        if f"{candidate_backend}/{model}" in failed_routes:
            continue
        candidates.append(
            (
                scoring.get_vendor_rating(
                    orchestrator.config, candidate_backend, model
                ),
                candidate_backend,
            )
        )
    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    for hired_rating, hired_backend in candidates:
        if check_vendor_quota(orchestrator, hired_backend) is False:
            mark_backend_quota_exhausted(orchestrator, hired_backend)
            continue
        orchestrator.state.setdefault("task_backend_overrides", {})[
            task_id
        ] = hired_backend
        orchestrator.save_state()
        log_warning(
            f"[!] Task {task_id} is struggling on internal staff ({effective_role}); hiring vendor '{hired_backend}' (rating {hired_rating}) to firefight."
        )
        return hired_backend
    return None
