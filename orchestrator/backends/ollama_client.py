"""Ollama HTTP client, model discovery, capability inspection, and request options."""

from __future__ import annotations

import base64
import json
import math
import os
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import requests

from orchestrator.backends import ollama_endpoint
from orchestrator.backends.local_resources import foreground_slot

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def _set_local_model_activity(
    orchestrator: AgentOrchestrator, activity: dict[str, Any] | None
) -> None:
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


def ollama_post(
    orchestrator: AgentOrchestrator,
    url: str,
    *,
    json: dict[str, Any],
    timeout: int | float,
    role: str,
) -> requests.Response:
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

    def activity(phase: str) -> None:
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
    orchestrator: AgentOrchestrator, force_refresh: bool = False
) -> set[str]:
    """Discover installed models from Ollama /api/tags endpoint without pulling or deleting."""
    from orchestrator.core.log import log_info

    try:
        base = ollama_endpoint.resolve(orchestrator)
    except requests.ConnectionError as exc:
        log_info(str(exc))
        return set()
    cached: tuple[float, set[str]] | None = getattr(
        orchestrator, "_installed_ollama_models_cache", None
    )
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
            models = {
                name
                for m in data.get("models", [])
                if isinstance((name := m.get("name")), str) and name
            }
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


def _ollama_metadata(
    data: dict[str, Any], capabilities: list[str]
) -> dict[str, object]:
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


def _configured_ollama_models(orchestrator: AgentOrchestrator) -> set[str]:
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


def _pinned_model_names(names: Iterable[object]) -> list[str]:
    """Real model names in a tier list (drops "", "auto" and "auto:<selector>")."""
    return [
        name
        for name in names
        if isinstance(name, str)
        and name
        and name != "auto"
        and not name.startswith("auto:")
    ]


def ollama_allowed_models(orchestrator: AgentOrchestrator, role: str) -> list[str]:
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


def _any_name_matches(names: Iterable[str], model: str) -> bool:
    return any(_ollama_model_matches(name, {model}) for name in names)


def ollama_auto_candidates(
    orchestrator: AgentOrchestrator,
    role: str,
    force_refresh: bool = False,
    *,
    images: bool = False,
) -> list[str]:
    """Sorted installed chat models an Ollama `auto` route may choose for `role`.

    With `images`, models whose reported capabilities lack `vision` are dropped;
    models with unknown capabilities (no metadata) stay, since the owner may have
    configured them.
    """
    from orchestrator.core.log import log_warning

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


def _may_see_images(meta: object) -> bool:
    """False only when `meta` lists capabilities and `vision` is not among them."""
    caps = meta.get("capabilities") if isinstance(meta, dict) else None
    return not isinstance(caps, list) or "vision" in caps


def _narrow_models(installed: set[str], only: Iterable[str] | None) -> set[str]:
    """`installed` limited to models matching a name in `only` (all when None)."""
    return {m for m in installed if only is None or _any_name_matches(only, m)}


def _fresh_chat_models(
    orchestrator: AgentOrchestrator, installed: set[str]
) -> dict[str, dict[str, object]] | None:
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
        catalog: dict[str, dict[str, object]] = cached[2]
        return catalog
    return None


def _endpoint_switched(
    orchestrator: AgentOrchestrator, base: str, *, allow_none: bool
) -> bool:
    if orchestrator.config.get("ollama_url", "auto") != "auto":
        return False
    resolved = getattr(orchestrator, "_resolved_ollama_url", None)
    return (
        (resolved != base)
        if allow_none
        else (resolved is not None and resolved != base)
    )


def discover_ollama_chat_models(
    orchestrator: AgentOrchestrator,
    force_refresh: bool = False,
    *,
    only: Iterable[str] | None = None,
) -> dict[str, dict[str, object]]:
    """Return installed models that Ollama reports as supporting completion.

    `only` limits discovery (and /api/show inspection) to installed models
    matching one of those names.

    A configured model whose inspection fails (slow cold start, connection error)
    stays a candidate and the result is not cached, so a later call retries.
    """
    from orchestrator.core.log import log_info, log_warning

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
    chat_models: dict[str, dict[str, object]] = {}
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
            if _endpoint_switched(orchestrator, base, allow_none=True):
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
            if _endpoint_switched(orchestrator, base, allow_none=False):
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


class InputContextExceeded(RuntimeError):
    """This request exceeds context capacity; the model remains available."""


def _resolve_think_option(
    requested: Any, metadata: Mapping[str, object]
) -> str | bool | None:
    controls = raw if isinstance((raw := metadata.get("thinking")), dict) else {}
    values = controls.get("values", [])
    if requested is None or not values:
        return None
    if any(type(requested) is type(value) and requested == value for value in values):
        think: Any = requested
    elif all(isinstance(value, bool) for value in values):
        enabled = bool(requested)
        think = enabled if enabled in values else controls.get("default")
    else:
        think = controls.get("default")
    return (
        think
        if any(type(think) is type(value) and think == value for value in values)
        else None
    )


def ollama_request_options(
    orchestrator: AgentOrchestrator, model: str, messages: Sequence[dict[str, Any]]
) -> tuple[dict[str, int], str | bool | None]:
    """Use discovered controls and bound context allocation by the host budget."""
    catalog = getattr(orchestrator, "_ollama_chat_models_cache", None)
    metadata: dict[str, object] = (
        next(
            (v for n, v in catalog[2].items() if _ollama_model_matches(model, {n})),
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
    think = _resolve_think_option(
        orchestrator.config.get("ollama_think", "high"), metadata
    )
    return options, think


def call_ollama(
    orchestrator: AgentOrchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
    image_paths: list[str] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    from orchestrator.core.log import log_error, log_info

    messages: list[dict[str, Any]] = []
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
    from orchestrator.backends import gpt

    if role.startswith("developer") and gpt.is_gpt_oss(model):
        return gpt.call(orchestrator, prompt, system_prompt, role, model, image_paths)
    log_info(f"Ollama calling model: {model}")
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "keep_alive": orchestrator.config.get("ollama_keep_alive", 0),
    }
    payload["options"], think = ollama_request_options(orchestrator, model, messages)
    if response_schema is not None:
        payload["format"] = response_schema
    no_think_models: set[str] = getattr(orchestrator, "_ollama_no_think_models", set())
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
        return cast(str, response.json()["message"]["content"])
    except requests.exceptions.RequestException as e:
        error_response = getattr(e, "response", None)
        detail = ""
        if error_response is not None and error_response.status_code == 400:
            detail = f": {error_response.text.strip()[:500]}"
        log_error(f"Failed to communicate with Ollama at {url}: {e}{detail}")
        raise RuntimeError(f"Ollama connection failed: {e}{detail}") from e
