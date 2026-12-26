"""Model calls (issue #84): pick and retry role model routes, then send each request to its backend adapter."""

import time
from collections.abc import Callable
from copy import deepcopy
from typing import Any, NoReturn

from orchestrator.core import log
from orchestrator.core.errors import (
    DeveloperCallLimitReached,
    ImplementationApprovalError,
    LocalReviewRefused,
    ResponseContractError,
    developer_error_signature,
)
from orchestrator.core.local_resources import LocalResourceBusy


# Each adapter looks the method up on the instance at call time, so tests that
# patch app.call_codex / app.call_agy / app.call_agent_ollama_fallback still apply.
def _ollama(
    app: Any,
    *,
    role: str,
    model: str,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict | None,
) -> str:
    return app.call_agent_ollama_fallback(
        role,
        prompt,
        system_prompt,
        model=model,
        **({"image_paths": image_paths} if image_paths else {}),
        **({"response_schema": response_schema} if response_schema is not None else {}),
    )


def _codex(
    app: Any,
    *,
    role: str,
    model: str,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict | None,
) -> str:
    return app.call_codex(prompt, system_prompt, role=role, model=model)


def _agy(
    app: Any,
    *,
    role: str,
    model: str,
    prompt: str,
    system_prompt: str | None,
    image_paths: list[str] | None,
    response_schema: dict | None,
) -> str:
    return app.call_agy(
        prompt,
        system_prompt,
        role=role,
        model=model,
        **({"response_schema": response_schema} if response_schema is not None else {}),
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
    model: str,
    prompt: str,
    system_prompt: str | None = None,
    image_paths: list[str] | None = None,
    response_schema: dict | None = None,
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


def _skip_failed_route(errors: list[str], route: str) -> None:
    log.log_info(f"Skipping unavailable model route: {route}")
    errors.append(f"{route}: skipped (failed earlier in this run)")


def _skip_quota_route(
    orchestrator, errors: list[str], route: str, backend: str
) -> bool:
    until = orchestrator.state.get("quota_exhausted_backends", {}).get(backend)
    if isinstance(until, (int, float)) and not isinstance(until, bool):
        remaining = max(1, int(until - time.time()))
        log.log_info(f"Skipping {route}: {backend} quota cooldown ({remaining}s left)")
        errors.append(f"{route}: skipped ({backend} quota cooldown, {remaining}s left)")
    return True


def _first_backend(orchestrator, role: str) -> str:
    routes = orchestrator.config.get("role_model_routes", {}).get(role)
    return routes[0][0] if routes else orchestrator.get_backend(role)


def _local_review_refused(orchestrator, role: str) -> bool:
    return role in REVIEW_ROLES and _first_backend(orchestrator, role) != "ollama"


def _review_routes(orchestrator, role: str, routes: list) -> list:
    if not _local_review_refused(orchestrator, role):
        return routes
    return [route for route in routes if route[0] != "ollama"]


def _refuse_local_review(orchestrator, role: str, reason: str) -> NoReturn:
    cooldowns = ""
    exhausted = orchestrator.state.get("quota_exhausted_backends", {})
    for backend, until in exhausted.items():
        numeric = isinstance(until, (int, float)) and not isinstance(until, bool)
        if backend != "ollama" and numeric and until > time.time():
            ends = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until))
            cooldowns += (
                f" {backend} is in quota cooldown until {ends} (local time) and is "
                "skipped until then, so continuing earlier pauses again unless "
                "another cloud route answers."
            )
    raise LocalReviewRefused(
        f"No cloud backend could answer for the {role}. Local Ollama was not used "
        "because the role's first configured backend is "
        f"{_first_backend(orchestrator, role)}.\n\n"
        f"1. `python3 orchestrator.py continue` retries the cloud routes.{cooldowns}\n"
        f"2. `python3 orchestrator.py set-backend {role} ollama`, then "
        "`python3 orchestrator.py continue`, accepts local reviews. This is a "
        "lasting config change that removes the role's cloud routes.\n\n"
        f"Details: {reason}"
    )


def _raise_routes_failed(
    orchestrator,
    role: str,
    errors: list,
    discovery_error,
    local_refused: bool,
    context_only: bool = False,
    contract_only: bool = False,
) -> NoReturn:
    from orchestrator.core.backends import InputContextExceeded
    from orchestrator.core.cloud_routing import ModelDiscoveryError

    detail = f"All configured routes failed for {role}: {'; '.join(errors)}"
    if local_refused:
        _refuse_local_review(orchestrator, role, detail)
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
    app,
    role: str,
    backend: str,
    model: str,
    route: str,
    prompt: str,
    response: str,
    validation_error: str,
    request_route: Callable[[str, str, str], str],
    validate_response: Callable[[str], str | None],
) -> tuple[str, str | None]:
    """Run one bounded QA correction attempt on the current route."""
    from orchestrator.roles.qa import qa_contract_diagnostic, qa_excerpt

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
        validation_error = validate_response(response)
        if not validation_error:
            return response, None
    return response, validation_error


def _failed_routes_for(state: dict, structured_qa: bool, task_id) -> list:
    if structured_qa:
        # Legacy global failures have no role provenance; keep them for other roles.
        return state.setdefault("qa_failed_model_routes", [])
    if task_id:
        return state.setdefault("task_failed_model_routes", {}).setdefault(task_id, [])
    return state.setdefault("failed_model_routes", [])


def _route_selection_inputs(app, role: str) -> list:
    """The role and settings that decide which routes a call may select."""
    from orchestrator.core import backends

    return [
        role,
        configured_role_routes(app, role),
        backends.ollama_allowed_models(app, role),
        app.config.get("max_ollama_routes_per_call", 2),
    ]


def record_task_routes(
    app,
    task_id: str,
    role: str,
    routes: list,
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


def recorded_task_routes(app, task_id: str, role: str) -> list | None:
    """The routes the task's last call selected; None without a matching record."""
    from orchestrator.core import backends

    record = (app.state.get("task_last_routes") or {}).get(task_id)
    if not isinstance(record, dict):
        return None
    if record.get("inputs") != _route_selection_inputs(app, role):
        return None
    configured = configured_role_routes(app, role)
    if any(
        backend == "ollama" for backend, _ in configured
    ) and backends.backend_available(app, "ollama"):
        recorded_candidates = record.get("ollama_candidates")
        if not isinstance(recorded_candidates, list):
            return None
        current_candidates = backends.ollama_auto_candidates(
            app, role, force_refresh=True
        )
        if list(current_candidates) != recorded_candidates:
            return None
    return record["routes"]


def _expand_ollama_routes(
    app, role: str, routes: list, prompt: str, implementing: bool, image_paths
) -> tuple[list | None, list[str] | None, str | None]:
    """Expand Ollama routes once; returns (expanded_routes, candidates, warning)."""
    from orchestrator.core import backends

    if not any(backend == "ollama" for backend, _ in routes):
        return None, None, None
    candidates = list(
        backends.ollama_auto_candidates(
            app, role, force_refresh=not implementing, images=bool(image_paths)
        )
    )
    if not candidates:
        warning = "No installed Ollama chat-capable models were discovered."
        log.log_warning(
            "No installed Ollama chat-capable models were discovered; skipping local routes."
        )
        return [route for route in routes if route[0] != "ollama"], [], warning
    ranked_models = None
    if app.config.get("ollama_router_enabled", True):
        task_summary = app._get_compact_task_summary(role, prompt)
        ranked_models = backends.route_ollama_model_with_router(
            app, role, candidates, task_summary
        )
    limit = max(0, int(app.config.get("max_ollama_routes_per_call", 2)))
    ordered_models = (ranked_models or candidates)[:limit]
    expanded = []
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
    app, role: str, backend: str | None = None
) -> list[list[str | None]]:
    """Build a single-route list for `role`'s configured backend when it has no routes."""
    chosen = backend if backend is not None else app.get_backend(role)
    if chosen not in ADAPTERS:
        raise ValueError(f"Unsupported backend: {chosen}")
    model = (
        "auto"
        if chosen in {"ollama", "codex"}
        else app.get_active_model_for_role(role, chosen)
    )
    return [[chosen, model]]


def configured_role_routes(app, role: str) -> list:
    """Return configured routes for `role`, or its single configured backend route."""
    routes = app.config.get("role_model_routes", {}).get(role, [])
    if routes:
        return routes
    try:
        return configured_backend_routes(app, role)
    except ValueError:
        return []


def call_role_model_routes(
    app,
    role: str,
    prompt: str,
    system_prompt: str | None = None,
    image_paths: list[str] | None = None,
    response_validator=None,
    response_schema: dict | None = None,
    *,
    routes: list | None = None,
) -> str | None:
    from orchestrator.core import backends
    from orchestrator.core.backends import InputContextExceeded
    from orchestrator.core.cloud_routing import ModelDiscoveryError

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

    def developer_retry_prompt(response: str, error: str) -> str:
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
    configured, routes = routes, _review_routes(app, role, routes)
    errors = []
    context_errors = 0
    contract_errors = 0
    discovery_error = None
    non_discovery_failure = False
    implementing = app.state.get("state") == "IMPLEMENTING" and role.startswith(
        "developer"
    )
    task_id = app.state.get("active_task_id") if implementing else None
    failed_routes = _failed_routes_for(app.state, structured_qa, task_id)

    effective_routes = list(routes)
    backend_override = (
        app.state.get("task_backend_overrides", {}).get(task_id) if task_id else None
    )
    if backend_override:
        effective_routes.sort(key=lambda route: route[0] != backend_override)
    expanded_routes, ollama_candidates, ollama_warning = _expand_ollama_routes(
        app, role, routes, prompt, implementing, image_paths
    )
    if expanded_routes is not None:
        effective_routes = expanded_routes
    if ollama_warning:
        non_discovery_failure = True
        errors.append(ollama_warning)

    if structured_qa:
        effective_routes = effective_routes[:2]
    available_backends = list(dict.fromkeys(route[0] for route in effective_routes))
    if (
        app.config.get("ollama_router_enabled", True)
        and len(available_backends) > 1
        and role not in app.config.get("fixed_route_order", [])
    ):
        ranked_backends = backends.route_ollama_model_with_router(
            app,
            role,
            available_backends,
            app._get_compact_task_summary(role, prompt),
            criteria={
                n: ROUTER_BACKEND_DESCRIPTIONS.get(n) for n in available_backends
            },
            require_installed=False,
        )
        if ranked_backends and set(ranked_backends) == set(available_backends):
            effective_routes.sort(key=lambda route: ranked_backends.index(route[0]))
    if backend_override:
        effective_routes.sort(key=lambda route: route[0] != backend_override)

    contract_failures = app._start_task_routes(
        task_id, role, effective_routes, ollama_candidates
    )
    try:
        max_developer_calls = max(
            0, int(app.config.get("max_developer_calls_per_task", 6))
        )
    except (TypeError, ValueError):
        max_developer_calls = 6

    def request_route(backend: str, model: str, request_prompt: str) -> str:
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

    for backend, model in effective_routes:
        route = f"{backend}/{model}"
        if not backends.backend_available(app, backend):
            non_discovery_failure = _skip_quota_route(app, errors, route, backend)
            continue
        if route in contract_failures:
            non_discovery_failure = True
            error = contract_failures[route].get(
                "error", "Developer output contract previously failed"
            )
            errors.append(f"{route}: {error}")
            log.log_info(f"Skipping contract-failed model route: {route}")
            continue
        if route in failed_routes:
            non_discovery_failure = True
            _skip_failed_route(errors, route)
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
                try:
                    retry_count = max(
                        0,
                        int(app.config.get("developer_contract_retries_per_route", 1)),
                    )
                except (TypeError, ValueError):
                    retry_count = 1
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
                        developer_retry_prompt(response, previous_error),
                    )
                    validation_error = validate_response(response)
                    if not validation_error:
                        break
            if validation_error:
                if backend == "agy" and response_schema is not None:
                    raise backends.agy_contract_error(app, validation_error, response)
                raise ResponseContractError(validation_error)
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
            exhausted = backends.quota_exhausted(error)
            if (
                not isinstance(
                    error,
                    (
                        ResponseContractError,
                        backends.InputContextExceeded,
                        ModelDiscoveryError,
                    ),
                )
                and not exhausted
                and route not in failed_routes
            ):
                failed_routes.append(route)
                app.save_state()
            if exhausted:
                backends.mark_backend_quota_exhausted(app, backend)
            log.log_warning(f"{route} failed: {error}; trying next route.")
    discovery = None if non_discovery_failure else discovery_error
    local_refused = len(routes) < len(configured)
    context_only = 0 < context_errors == len(errors)
    contract_only = 0 < contract_errors == len(errors)
    _raise_routes_failed(
        app, role, errors, discovery, local_refused, context_only, contract_only
    )
