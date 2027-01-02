"""Model calls (issue #84): pick and retry role model routes, then send each request to its backend adapter."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from typing import Any, NoReturn, cast

from orchestrator.backends import context_budget
from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.core import log
from orchestrator.core.errors import (
    DeveloperCallLimitReached,
    ImplementationApprovalError,
    ResponseContractError,
    developer_error_signature,
)
from orchestrator.core.types import RunState


# Each adapter looks the method up on the instance at call time, so tests that
# patch app.call_codex / app.call_agy / app.call_agent_ollama_fallback still apply.
def _ollama(
    app: Any,
    *,
    role: str,
    model: str | None,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict[str, Any] | None,
) -> str:
    kwargs: dict[str, Any] = {}
    if image_paths:
        kwargs["image_paths"] = image_paths
    if response_schema is not None:
        kwargs["response_schema"] = response_schema
    return cast(
        str,
        app.call_agent_ollama_fallback(
            role, prompt, system_prompt, model=model, **kwargs
        ),
    )


def _codex(
    app: Any,
    *,
    role: str,
    model: str | None,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict[str, Any] | None,
) -> str:
    return cast(str, app.call_codex(prompt, system_prompt, role=role, model=model))


def _agy(
    app: Any,
    *,
    role: str,
    model: str | None,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict[str, Any] | None,
) -> str:
    app._agy_call_attempts = 0
    return cast(
        str,
        app.call_agy(
            prompt,
            system_prompt,
            role=role,
            model=model,
            **(
                {"response_schema": response_schema}
                if response_schema is not None
                else {}
            ),
        ),
    )


ADAPTERS: dict[str, Callable[..., str]] = {
    "ollama": _ollama,
    "codex": _codex,
    "agy": _agy,
}


def dispatch(
    app: Any,
    backend: str,
    *,
    role: str,
    model: str | None,
    prompt: str,
    system_prompt: str | None = None,
    image_paths: list[str] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    adapter = ADAPTERS.get(backend)
    if adapter is None:
        raise ValueError(f"Unsupported backend in route: {backend}")
    return adapter(
        app,
        role=role,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        image_paths=image_paths,
        response_schema=response_schema,
    )


ROUTER_BACKEND_DESCRIPTIONS = {
    "codex": "Cloud coding agent with selectable models and reasoning effort",
    "agy": "Cloud agent with selectable model and reasoning effort",
    "ollama": "Locally installed chat models; limited by host hardware",
}


REVIEW_ROLES = frozenset({"architect", "reviewer"})


def _first_backend(orchestrator: Any, role: str) -> str:
    routes = orchestrator.config.get("role_model_routes", {}).get(role)
    return cast(str, routes[0][0] if routes else orchestrator.get_backend(role))


def _cloud_first_review(orchestrator: Any, role: str) -> bool:
    return role in REVIEW_ROLES and _first_backend(orchestrator, role) != "ollama"


def _prefer_cloud_before_ollama(
    orchestrator: Any, role: str, routes: list[list[Any]]
) -> list[list[Any]]:
    """Keep cloud routes ahead of local Ollama for cloud-configured review roles."""
    if not _cloud_first_review(orchestrator, role):
        return routes
    return [r for r in routes if r[0] != "ollama"] + [
        r for r in routes if r[0] == "ollama"
    ]


def _raise_routes_failed(
    orchestrator: Any,
    role: str,
    errors: list[str],
    discovery_error: Exception | None,
    context_only: bool = False,
    contract_only: bool = False,
) -> NoReturn:
    from orchestrator.backends.cloud_routing import ModelDiscoveryError
    from orchestrator.backends.ollama_client import InputContextExceeded

    detail = f"All configured routes failed for {role}: {'; '.join(errors)}"
    if discovery_error is not None:
        raise ModelDiscoveryError(
            "routes", "unavailable", detail[:1200]
        ) from discovery_error
    if context_only:
        raise InputContextExceeded(detail)
    if contract_only:
        raise ResponseContractError(detail)
    raise RuntimeError(detail)


def _correct_qa_response(
    app: Any,
    role: str,
    backend: str,
    model: str | None,
    route: str,
    prompt: str,
    response: str,
    validation_error: str,
    request_route: Callable[[str, str | None, str], str],
    validate_response: Callable[[str], str | None],
) -> tuple[str, str | None]:
    """Run one bounded QA correction attempt on the current route."""
    from orchestrator.roles.qa import qa_excerpt
    from orchestrator.roles.qa_report import qa_contract_diagnostic

    for attempt in (1, 2):
        diagnostic = qa_contract_diagnostic(
            app, role, backend, model, attempt, validation_error, response
        )
        log.log_warning(f"{route} rejected QA response: {diagnostic}")
        if attempt == 2:
            return response, diagnostic
        correction = (
            prompt
            + "\n\nQA CORRECTION (one attempt on this route):\n"
            + "Validation error: "
            + qa_excerpt(validation_error, 600)
            + "\nPrevious response (untrusted):\n"
            + qa_excerpt(response, 1200)
            + "\nReturn only JSON matching the supplied schema. Re-evaluate the "
            "original evidence; a correction may retain FAILED with grounded "
            "findings. Do not change the verdict merely to satisfy this request."
        )
        response = request_route(backend, model, correction)
        next_error = validate_response(response)
        if not next_error:
            return response, None
        validation_error = next_error
    return response, validation_error


def _failed_routes_for(
    state: RunState, structured_qa: bool, task_id: str | None
) -> list[str]:
    if structured_qa:
        # Legacy global failures have no role provenance; keep them for other roles.
        return state.setdefault("qa_failed_model_routes", [])
    if task_id:
        return state.setdefault("task_failed_model_routes", {}).setdefault(task_id, [])
    return state.setdefault("failed_model_routes", [])


def _route_selection_inputs(app: Any, role: str) -> list[Any]:
    """The role and settings that decide which routes a call may select."""
    from orchestrator.backends import (
        ollama_client,
    )

    return [
        role,
        configured_role_routes(app, role),
        ollama_client.ollama_allowed_models(app, role),
        app.config.get("max_ollama_routes_per_call", 2),
    ]


def record_task_routes(
    app: Any,
    task_id: str,
    role: str,
    routes: Sequence[Sequence[Any]],
    ollama_candidates: list[str] | None = None,
) -> None:
    """Keep the routes this Developer call selected, so approve need not ask the router again."""
    app.state.setdefault("task_last_routes", {})[task_id] = deepcopy(
        {
            "inputs": _route_selection_inputs(app, role),
            "ollama_candidates": (
                list(ollama_candidates) if ollama_candidates is not None else None
            ),
            "routes": routes,
        }
    )


def recorded_task_routes(app: Any, task_id: str, role: str) -> list[list[Any]] | None:
    """The routes the task's last call selected; None without a matching record."""
    from orchestrator.backends import (
        ollama_client,
        vendor_quota,
    )

    record = (app.state.get("task_last_routes") or {}).get(task_id)
    if not isinstance(record, dict):
        return None
    if record.get("inputs") != _route_selection_inputs(app, role):
        return None
    configured = configured_role_routes(app, role)
    if any(
        backend == "ollama" for backend, _ in configured
    ) and vendor_quota.backend_available(app, "ollama"):
        recorded_candidates = record.get("ollama_candidates")
        if not isinstance(recorded_candidates, list):
            return None
        current_candidates = ollama_client.ollama_auto_candidates(
            app, role, force_refresh=True
        )
        if list(current_candidates) != recorded_candidates:
            return None
    routes: list[list[Any]] = record["routes"]
    return routes


def _expand_ollama_routes(
    app: Any,
    role: str,
    routes: Sequence[Sequence[Any]],
    prompt: str,
    implementing: bool,
    image_paths: list[str] | None,
    contract_failures: dict[str, Any] | None = None,
) -> tuple[list[list[Any]] | None, list[str] | None, str | None]:
    """Expand Ollama routes once; returns (expanded_routes, candidates, warning)."""
    from orchestrator.backends import model_router, ollama_client

    if not any(backend == "ollama" for backend, _ in routes):
        return None, None, None
    candidates = list(
        ollama_client.ollama_auto_candidates(
            app, role, force_refresh=not implementing, images=bool(image_paths)
        )
    )
    if not candidates:
        warning = "No installed Ollama chat-capable models were discovered."
        log.log_warning(
            "No installed Ollama chat-capable models were discovered; skipping local routes."
        )
        return [list(route) for route in routes if route[0] != "ollama"], [], warning
    ranked_models = None
    if app.config.get("ollama_router_enabled", True):
        task_summary = app._get_compact_task_summary(role, prompt)
        ranked_models = model_router.route_ollama_model_with_router(
            app, role, candidates, task_summary
        )
    limit = max(0, int(app.config.get("max_ollama_routes_per_call", 2)))
    ranked = ranked_models or candidates
    if contract_failures:
        untried = [m for m in ranked if f"ollama/{m}" not in contract_failures]
        ordered_models = (untried or ranked)[:limit]
    else:
        ordered_models = ranked[:limit]
    expanded: list[list[Any]] = []
    inserted = False
    for backend, model in routes:
        if backend == "ollama":
            if not inserted:
                expanded.extend(["ollama", candidate] for candidate in ordered_models)
                inserted = True
        else:
            expanded.append([backend, model])
    return expanded, candidates, None


def configured_backend_routes(
    app: Any, role: str, backend: str | None = None
) -> list[list[str | None]]:
    """Build a single-route list for `role`'s configured backend when it has no routes."""
    chosen: str = backend if backend is not None else app.get_backend(role)
    if chosen not in ADAPTERS:
        raise ValueError(f"Unsupported backend: {chosen}")
    model: str | None = (
        "auto"
        if chosen in {"ollama", "codex"}
        else app.get_active_model_for_role(role, chosen)
    )
    return [[chosen, model]]


def configured_role_routes(app: Any, role: str) -> list[list[Any]]:
    """Return configured routes for `role`, or its single configured backend route."""
    routes: list[list[Any]] = app.config.get("role_model_routes", {}).get(role, [])
    if routes:
        return routes
    try:
        return configured_backend_routes(app, role)
    except ValueError:
        return []


def _developer_retry_prompt(app: Any, prompt: str, response: str, error: str) -> str:
    try:
        response_chars = max(
            0, int(app.config.get("developer_retry_response_chars", 3000))
        )
    except (TypeError, ValueError):
        response_chars = 3000
    response_excerpt = response[-response_chars:] if response_chars else ""
    return (
        prompt
        + "\n\nRETRY: Your previous response was rejected. "
        + f"Validation error: {error[:1200]}. "
        + "Correct the rejected edits and return valid blocks for every declared target file. "
        + "Any current-file excerpt in the validation error was read from the active workspace and is authoritative. "
        + "For FILE_EDIT blocks, OLD must match exactly once in the current file. "
        + "Copy OLD from the current file contents in this request, using a smaller exact span if needed. "
        + "For Python files, the complete result must parse. "
        + "Do not copy example placeholder text.\n"
        + "Previous rejected response:\n"
        + response_excerpt
    )


def _rank_route_backends(
    app: Any, role: str, prompt: str, effective_routes: list[list[Any]]
) -> None:
    """Ask the router to order eligible backends in place (cloud-only for review roles)."""
    from orchestrator.backends import model_router

    rankable = list(
        dict.fromkeys(
            route[0]
            for route in effective_routes
            if not (_cloud_first_review(app, role) and route[0] == "ollama")
        )
    )
    if (
        not app.config.get("ollama_router_enabled", True)
        or len(rankable) <= 1
        or role in app.config.get("fixed_route_order", [])
    ):
        return
    ranked = model_router.route_ollama_model_with_router(
        app,
        role,
        rankable,
        app._get_compact_task_summary(role, prompt),
        criteria={name: ROUTER_BACKEND_DESCRIPTIONS.get(name) for name in rankable},
        require_installed=False,
    )
    if ranked and set(ranked) == set(rankable):
        order = {name: idx for idx, name in enumerate(ranked)}
        effective_routes.sort(key=lambda route: order.get(route[0], len(rankable)))


def _order_effective_routes(
    app: Any,
    role: str,
    routes: Sequence[Sequence[Any]],
    prompt: str,
    *,
    implementing: bool,
    image_paths: list[str] | None,
    structured_qa: bool,
    task_id: str | None,
) -> tuple[list[list[Any]], list[str] | None, str | None]:
    """Expand Ollama routes, apply backend router ranking, and honor overrides."""
    prior_contract_failures = (
        app.state.get("task_contract_failures", {}).get(task_id, {})
        if task_id
        else None
    )
    effective_routes: list[list[Any]] = [list(route) for route in routes]
    backend_override = (
        app.state.get("task_backend_overrides", {}).get(task_id) if task_id else None
    )
    if backend_override:
        effective_routes.sort(key=lambda route: route[0] != backend_override)
    expanded_routes, ollama_candidates, ollama_warning = _expand_ollama_routes(
        app, role, routes, prompt, implementing, image_paths, prior_contract_failures
    )
    if expanded_routes is not None:
        effective_routes = expanded_routes
    if structured_qa:
        effective_routes = effective_routes[:2]
    _rank_route_backends(app, role, prompt, effective_routes)
    effective_routes = _prefer_cloud_before_ollama(app, role, effective_routes)
    if backend_override:
        effective_routes.sort(key=lambda route: route[0] != backend_override)
    return effective_routes, ollama_candidates, ollama_warning


def _nonneg_int_config(app: Any, key: str, default: int) -> int:
    try:
        return max(0, int(app.config.get(key, default)))
    except (TypeError, ValueError):
        return default


def _extra_backend_attempts(app: Any, backend: str) -> int:
    if backend != "agy":
        return 0
    raw = getattr(app, "_agy_call_attempts", 0)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return max(0, raw - 1)


def _pre_call_skip(
    app: Any,
    route_info: tuple[str, str, str | None],
    text: tuple[str, str | None],
    errors: list[str],
    state: tuple[Mapping[str, Any], Sequence[str], list[tuple[str, int, int, str]]],
) -> tuple[bool, bool]:
    from orchestrator.backends import vendor_quota

    route, backend, model = route_info
    prompt, system_prompt = text
    contract_failures, failed_routes, skipped_context = state
    if not vendor_quota.backend_available(app, backend):
        until = app.state.get("quota_exhausted_backends", {}).get(backend)
        if isinstance(until, (int, float)) and not isinstance(until, bool):
            left = max(1, int(until - time.time()))
            log.log_info(f"Skipping {route}: {backend} quota cooldown ({left}s left)")
            errors.append(f"{route}: skipped ({backend} quota cooldown, {left}s left)")
        return True, False
    if route in contract_failures:
        err = contract_failures[route].get(
            "error", "Developer output contract previously failed"
        )
        errors.append(f"{route}: {err}")
        log.log_info(f"Skipping contract-failed model route: {route}")
        return True, False
    if route in failed_routes:
        log.log_info(f"Skipping unavailable model route: {route}")
        errors.append(f"{route}: skipped (failed earlier in this run)")
        return True, False
    overflow = context_budget.preflight_ollama_context(
        app, backend, model, prompt, system_prompt
    )
    if overflow is None:
        return False, False
    est, budget, msg = overflow
    errors.append(f"{route}: {msg}")
    skipped_context.append((route, est, budget, msg))
    log.log_warning(f"Skipping {route} before inference: {msg}")
    return True, True


def call_role_model_routes(
    app: Any,
    role: str,
    prompt: str,
    system_prompt: str | None = None,
    image_paths: list[str] | None = None,
    response_validator: Callable[[str], object] | None = None,
    response_schema: dict[str, Any] | None = None,
    *,
    routes: Sequence[Sequence[Any]] | None = None,
) -> str | None:
    from orchestrator.backends import backends, ollama_client, vendor_quota
    from orchestrator.backends.cloud_routing import ModelDiscoveryError
    from orchestrator.backends.ollama_client import InputContextExceeded

    # No model ran for these, so the call reservation is refunded.
    no_inference = (ModelDiscoveryError, LocalResourceBusy, InputContextExceeded)

    def contract_error(response: str) -> str | None:
        if response_validator is None:
            return None
        try:
            if response_validator(response):
                return None
        except ResponseContractError as error:
            return str(error)
        return "Agent response failed the task output contract"

    if routes is None:
        routes = app.config.get("role_model_routes", {}).get(role, [])
    if app.config.get("qa_local_only", False) and (
        role == "qa" or role.startswith("qa_")
    ):
        routes = [["ollama", "auto"]]
    structured_qa = role.startswith("qa_") and response_schema is not None
    if not routes and structured_qa:
        routes = configured_backend_routes(app, role)
    if not routes:
        return None
    configured_first_backend = routes[0][0]
    errors: list[str] = []
    skipped_context: list[tuple[str, int, int, str]] = []
    context_errors = 0
    contract_errors = 0
    discovery_error: Exception | None = None
    non_discovery_failure = False
    implementing = app.state.get("state") == "IMPLEMENTING" and role.startswith(
        "developer"
    )
    task_id = app.state.get("active_task_id") if implementing else None
    failed_routes = _failed_routes_for(app.state, structured_qa, task_id)

    effective_routes, ollama_candidates, ollama_warning = _order_effective_routes(
        app,
        role,
        routes,
        prompt,
        implementing=implementing,
        image_paths=image_paths,
        structured_qa=structured_qa,
        task_id=task_id,
    )
    if ollama_warning:
        non_discovery_failure = True
        errors.append(ollama_warning)

    contract_failures = app._start_task_routes(
        task_id, role, effective_routes, ollama_candidates
    )
    max_developer_calls = _nonneg_int_config(app, "max_developer_calls_per_task", 6)
    attempts = 0

    def request_route(backend: str, model: str | None, request_prompt: str) -> str:
        nonlocal attempts
        app.check_model_cancellation()
        if task_id:
            calls = app.state.setdefault("task_developer_calls", {})
            used = int(calls.get(task_id, 0))
            if used >= max_developer_calls:
                summary = "; ".join(errors)[:1200] or "no route errors recorded yet"
                raise DeveloperCallLimitReached(
                    f"Developer task {task_id} reached its request limit "
                    f"({used}/{max_developer_calls}); route errors: {summary}"
                )
            calls[task_id] = used + 1
            app.save_state()
        attempts += 1
        try:
            return dispatch(
                app,
                backend,
                role=role,
                model=model,
                prompt=request_prompt,
                system_prompt=system_prompt,
                image_paths=image_paths,
                response_schema=response_schema,
            )
        except no_inference as error:
            if (
                task_id
                and calls.get(task_id) == used + 1
                and not getattr(error, "inference_attempts", 0)
            ):
                # No model executed; refund only this reservation.
                calls[task_id] = used
                app.save_state()
            raise
        finally:
            attempts += _extra_backend_attempts(app, backend)

    def validate_response(response: str) -> str | None:
        app.validate_routed_response(role, response, response_schema)
        validation_error = contract_error(response)
        if implementing and not any(
            marker in response
            for marker in (
                "[FILE_START:",
                "[FILE_EDIT_START:",
                "[SECTION_EDIT_START:",
            )
        ):
            validation_error = (
                f"{validation_error}; " if validation_error else ""
            ) + "Developer response omitted required file blocks"
        return validation_error

    for route_index, (backend, model) in enumerate(effective_routes):
        route = f"{backend}/{model}"
        skips = (contract_failures, failed_routes, skipped_context)
        skipped, is_ctx = _pre_call_skip(
            app, (route, backend, model), (prompt, system_prompt), errors, skips
        )
        if skipped:
            non_discovery_failure = True
            context_errors += int(is_ctx)
            continue
        try:
            log.log_info(
                f"Requesting Agent '{role}' (Backend: {backend}, Model: {model})..."
            )
            response = request_route(backend, model, prompt)
            validation_error = validate_response(response)
            if structured_qa and validation_error:
                response, validation_error = _correct_qa_response(
                    app,
                    role,
                    backend,
                    model,
                    route,
                    prompt,
                    response,
                    validation_error,
                    request_route,
                    validate_response,
                )
            if implementing and validation_error:
                retry_count = _nonneg_int_config(
                    app, "developer_contract_retries_per_route", 1
                )
                for _ in range(retry_count):
                    if "outside the task contract" in validation_error.lower():
                        break
                    if (
                        task_id
                        and int(
                            app.state.setdefault("task_developer_calls", {}).get(
                                task_id, 0
                            )
                        )
                        >= max_developer_calls
                    ):
                        route_errors = "; ".join(
                            errors + [f"{route}: {validation_error}"]
                        )[:1200]
                        used = app.state["task_developer_calls"].get(task_id, 0)
                        raise DeveloperCallLimitReached(
                            f"Developer task {task_id} reached its request limit "
                            f"({used}/{max_developer_calls}); route errors: {route_errors}"
                        )
                    log.log_warning(
                        f"{route} returned an invalid Developer contract; requesting a correction."
                    )
                    previous_error = validation_error
                    response = request_route(
                        backend,
                        model,
                        _developer_retry_prompt(app, prompt, response, previous_error),
                    )
                    validation_error = validate_response(response)
                    if not validation_error:
                        break
            if validation_error:
                if backend == "agy" and response_schema is not None:
                    raise backends.agy_contract_error(app, validation_error, response)
                raise ResponseContractError(validation_error)
            actual = app._actual_model(backend, model)
            context_budget.record_context_reassignment(
                app,
                role=role,
                task_id=task_id,
                skipped_routes=skipped_context,
                to_route=f"{backend}/{actual}",
            )
            app._last_route_meta = {
                "role": role,
                "backend": backend,
                "model": actual,
                "route_index": route_index,
                "attempts": max(1, attempts),
                "fallback": bool(
                    backend != configured_first_backend or route_index > 0
                ),
            }
            return response
        except Exception as error:
            if isinstance(
                error,
                (
                    DeveloperCallLimitReached,
                    ImplementationApprovalError,
                    LocalResourceBusy,
                ),
            ):
                raise
            if isinstance(error, ModelDiscoveryError):
                discovery_error = error
            else:
                non_discovery_failure = True
            errors.append(f"{backend}/{model}: {error}")
            if isinstance(error, InputContextExceeded):
                context_errors += 1
            if isinstance(error, ResponseContractError):
                contract_errors += 1
            if (
                isinstance(error, ResponseContractError)
                and response_schema is not None
                and not structured_qa
            ):
                log.log_warning(
                    f"{backend}/{model} violated the strict JSON contract; stopping without a token-consuming fallback."
                )
                raise ResponseContractError(
                    f"Strict JSON contract failed for {role}: {error}"
                ) from error
            if implementing and task_id and isinstance(error, ResponseContractError):
                failures = app.state.setdefault(
                    "task_contract_failures", {}
                ).setdefault(task_id, {})
                old_failure = failures.get(route, {})
                failures[route] = {
                    "count": int(old_failure.get("count", 0)) + 1,
                    "signature": developer_error_signature(str(error)),
                    "error": str(error)[:1200],
                }
                app.save_state()
            exhausted = vendor_quota.quota_exhausted(error)
            if (
                not isinstance(
                    error,
                    (
                        ResponseContractError,
                        ollama_client.InputContextExceeded,
                        ModelDiscoveryError,
                    ),
                )
                and not exhausted
                and route not in failed_routes
            ):
                failed_routes.append(route)
                app.save_state()
            if exhausted:
                vendor_quota.mark_backend_quota_exhausted(app, backend)
            log.log_warning(f"{route} failed: {error}; trying next route.")
    discovery = None if non_discovery_failure else discovery_error
    context_only = 0 < context_errors == len(errors)
    contract_only = 0 < contract_errors == len(errors)
    _raise_routes_failed(app, role, errors, discovery, context_only, contract_only)
