"""Model adapter invocation, telemetry recording, delivery tracking, and routing."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.backends import model_calls
from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.core import log
from orchestrator.core.errors import ModelCallCancelled, ResponseContractError
from orchestrator.memory.memory_inject import system_prompt_for

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

_DEVELOPER_BLOCK_MARKERS = (
    "[FILE_START:",
    "[FILE_EDIT_START:",
    "[SECTION_EDIT_START:",
)


def _needs_file_block_hint(role: str, prompt: str) -> bool:
    """A prompt that already names a block format keeps its own contract."""
    return role.startswith("developer") and not any(
        marker in prompt for marker in _DEVELOPER_BLOCK_MARKERS
    )


def get_backend(self: AgentOrchestrator, role: str) -> str:
    from orchestrator.backends import backends

    return backends.get_backend(self, role)


def get_active_model_for_role(
    self: AgentOrchestrator, role: str, backend: str
) -> str | None:
    from orchestrator.backends import backends

    return backends.get_active_model_for_role(self, role, backend)


def call_ollama(
    self: AgentOrchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
    image_paths: list[str] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    from orchestrator.backends import ollama_client

    selected_model = model or self.get_active_model_for_role(role, "ollama")
    return self._call_with_usage(
        role,
        "ollama",
        selected_model,
        prompt,
        system_prompt,
        lambda: ollama_client.call_ollama(
            self,
            prompt,
            system_prompt,
            role,
            selected_model,
            image_paths,
            **(
                {"response_schema": response_schema}
                if response_schema is not None
                else {}
            ),
        ),
        image_paths=image_paths,
    )


def call_codex(
    self: AgentOrchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
) -> str:
    from orchestrator.backends import backends

    selected_model = model or self.get_active_model_for_role(role, "codex")
    return self._call_with_usage(
        role,
        "codex",
        selected_model,
        prompt,
        system_prompt,
        lambda: backends.call_codex(self, prompt, system_prompt, role, model),
    )


def call_agy(
    self: AgentOrchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    from orchestrator.backends import backends

    selected_model = model or self.get_active_model_for_role(role, "agy")
    return self._call_with_usage(
        role,
        "agy",
        selected_model,
        prompt,
        system_prompt,
        lambda: backends.call_agy(
            self,
            prompt,
            system_prompt,
            role,
            model,
            **(
                {"response_schema": response_schema}
                if response_schema is not None
                else {}
            ),
        ),
    )


def token_fallback_model(
    self: AgentOrchestrator, role: str, error: Exception
) -> str | None:
    from orchestrator.backends import backends

    return backends.token_fallback_model(self, role, error)


def escalate_developer_backend(self: AgentOrchestrator) -> None:
    from orchestrator.backends import backends

    backends.escalate_developer_backend(self)


def maybe_hire_vendor(self: AgentOrchestrator, task: dict[str, Any]) -> str | None:
    from orchestrator.backends import backends

    return backends.maybe_hire_vendor(self, task)


def call_manager(
    self: AgentOrchestrator,
    prompt: str,
    system_prompt: str | None = None,
    response_validator: Callable[[str], bool] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    return self.call_agent(
        "manager",
        prompt,
        system_prompt,
        response_validator=response_validator,
        response_schema=response_schema,
    )


def call_agent_ollama_fallback(
    self: AgentOrchestrator,
    role: str,
    prompt: str,
    system_prompt: str | None = None,
    model: str | None = None,
    image_paths: list[str] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    if _needs_file_block_hint(role, prompt):
        prompt += (
            "\n\nCRITICAL: You do not have access to terminal tools. "
            "To modify files, you must output your changes using this exact block format:\n"
            "[FILE_START: path/to/file.ext]\n"
            "full file content here\n"
            "[FILE_END: path/to/file.ext]\n\n"
            "Any modifications outside this format will be ignored. Write only complete file contents inside the blocks."
        )
    call_kwargs: dict[str, Any] = {}
    if image_paths:
        call_kwargs["image_paths"] = image_paths
    if response_schema is not None:
        call_kwargs["response_schema"] = response_schema
    if model:
        return self.call_ollama(
            prompt, system_prompt, role=role, model=model, **call_kwargs
        )

    from orchestrator.backends import model_router, ollama_client

    candidates = ollama_client.ollama_auto_candidates(self, role, force_refresh=True)
    if not candidates:
        raise RuntimeError(
            f"No installed Ollama chat-capable model for {role}; the log names missing configured models."
        )
    ranked = None
    if self.config.get("ollama_router_enabled", True):
        ranked = model_router.route_ollama_model_with_router(
            self,
            role,
            candidates,
            self._get_compact_task_summary(role, prompt),
        )
    ordered_models = ranked or candidates
    errors = []
    for candidate in ordered_models:
        try:
            return self.call_ollama(
                prompt, system_prompt, role=role, model=candidate, **call_kwargs
            )
        except LocalResourceBusy:
            raise
        except Exception as error:  # noqa: BLE001 - collected and re-raised below
            errors.append(f"{candidate}: {error}")
    raise RuntimeError(
        f"All installed Ollama chat-capable models failed for {role}: {'; '.join(errors)}"
    )


def _backend_attempts(self: AgentOrchestrator, backend: str) -> int:
    if backend == "ollama":
        raw = getattr(self, "_ollama_chat_attempts", 1)
    elif backend == "agy":
        raw = getattr(self, "_agy_call_attempts", 1)
    else:
        return 1
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 1
    return max(1, raw)


def _record_usage(
    self: AgentOrchestrator,
    role: str,
    backend: str,
    model: str | None,
    prompt: str,
    system_prompt: str | None,
    output: str | None,
    started: float,
    image_paths: list[str] | None,
    error: BaseException | None = None,
) -> None:
    """One finished model call: usage metadata, then its text for training data."""
    from orchestrator.backends import telemetry
    from orchestrator.memory import training_log

    model = self._actual_model(backend, model)
    attempts = _backend_attempts(self, backend)
    telemetry.record_call(
        self,
        role=role,
        backend=backend,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        output=output,
        elapsed_seconds=time.monotonic() - started,
        image_count=len(image_paths or []),
        error=error,
        attempts=attempts,
    )
    training_log.record_call(
        self,
        role=role,
        backend=backend,
        model=model,
        system_prompt=system_prompt,
        prompt=prompt,
        output=output,
        ok=error is None,
    )


def _call_with_usage(
    self: AgentOrchestrator,
    role: str,
    backend: str,
    model: str | None,
    prompt: str,
    system_prompt: str | None,
    callback: Callable[[], str],
    image_paths: list[str] | None = None,
) -> str:
    if (
        self.config.get("qa_local_only", False)
        and (role == "qa" or role.startswith("qa_"))
        and backend != "ollama"
    ):
        raise RuntimeError("QA is restricted to local Ollama models.")
    started = time.monotonic()
    if backend == "ollama":
        self._ollama_chat_attempts = 0
    if backend == "agy":
        self._agy_call_attempts = 0
    if backend in {"codex", "agy"}:
        self._resolved_cloud_model = None
    record = (role, backend, model, prompt, system_prompt)
    try:
        self.check_model_cancellation()
        response = callback()
        self.check_model_cancellation()
    except (Exception, ModelCallCancelled) as error:
        if isinstance(error, LocalResourceBusy):
            attempts = self._ollama_chat_attempts if backend == "ollama" else 0
            setattr(error, "inference_attempts", attempts)
            if not attempts:
                raise
        self._record_usage(*record, None, started, image_paths, error)
        raise
    self._record_usage(*record, response, started, image_paths)
    return self._record_delivery(role, backend, model, response)


def _actual_model(
    self: AgentOrchestrator, backend: str, model: str | None
) -> str | None:
    """The model that ran: codex and agy resolve selectors such as "auto"."""
    if backend in {"codex", "agy"}:
        return getattr(self, "_resolved_cloud_model", None) or model
    return model


def _start_agent_call(self: AgentOrchestrator, role: str) -> str:
    """Forget `role`'s last delivery so a call that fails on every route is not
    blamed on an older call's backend; return the configured backend."""
    self.state.get("delivered_backends", {}).pop(role, None)
    self.state.get("review_verdicts", {}).pop(role, None)
    self._last_delivery = None
    self._last_route_meta = None
    self._agy_call_attempts = 0
    return self.get_backend(role)


def _record_delivery(
    self: AgentOrchestrator, role: str, backend: str, model: str | None, response: str
) -> str:
    """Remember which backend last returned a response for `role`, and who
    delivered the active task. Persisted in state (so it survives
    `continue`/`step`) and scoped by `run_id`."""
    run_id = self.state.get("run_id")
    self.state.setdefault("delivered_backends", {})[role] = [run_id, backend]
    self._last_delivery = (role, backend, self._actual_model(backend, model))
    task_id = self.state.get("active_task_id")
    if task_id and role.startswith("developer_"):
        self.state.setdefault("task_deliveries", {})[task_id] = [
            run_id,
            role,
            backend,
            self._actual_model(backend, model),
        ]
    return response


def delivered_backend(self: AgentOrchestrator, role: str, default: str) -> str:
    """Backend whose model call last succeeded for `role` in this run, as
    recorded in state; `default` when none is recorded."""
    record = self.state.get("delivered_backends", {}).get(role)
    if not isinstance(record, (list, tuple)) or len(record) != 2:
        return default
    run_id, backend = record
    return str(backend) if backend and run_id == self.state.get("run_id") else default


def delivery_source(self: AgentOrchestrator, role: str) -> dict[str, Any]:
    """Backend, model and routing metadata that last answered `role`; {} when unrecorded."""
    delivery = getattr(self, "_last_delivery", None)
    if not delivery or delivery[0] != role:
        return {}
    _, backend, model = delivery
    routes = self.config.get("role_model_routes", {}).get(role)
    first = routes[0] if routes else [self.get_backend(role)]
    configured = "/".join(map(str, first))
    meta = getattr(self, "_last_route_meta", None)
    if (
        isinstance(meta, dict)
        and meta.get("role") == role
        and meta.get("backend") == backend
    ):
        route_index = int(meta.get("route_index", 0))
        attempts = max(1, int(meta.get("attempts", 1)))
        fallback = bool(meta.get("fallback", backend != first[0]))
    else:
        route_index = 0
        attempts = 1
        fallback = backend != first[0]
    if backend != first[0]:
        log.log_warning(
            f"The {role} verdict came from {backend}/{model} "
            f"(fallback, route #{route_index}, {attempts} attempt(s)), "
            f"not the configured {configured}."
        )
    return {
        "backend": backend,
        "model": model,
        "configured_route": configured,
        "route_index": route_index,
        "attempts": attempts,
        "fallback": fallback,
    }


def save_verdict(
    self: AgentOrchestrator, role: str, path: Path, data: dict[str, Any]
) -> None:
    """Write a review verdict, naming who gave it when a call recorded that.
    The caller saves the state."""
    source = self.delivery_source(role)
    verdict = {"status": data["status"], **source}
    self.state.setdefault("review_verdicts", {})[role] = verdict
    record = {**data, "reviewed_by": source} if source else data
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")


def _get_compact_task_summary(self: AgentOrchestrator, role: str, prompt: str) -> str:
    """Extract a short, non-leaking summary of the task for Ollama router decision routing."""
    task_id = self.state.get("active_task_id")
    if task_id:
        tasks = self.state.get("tasks", [])
        for t in tasks:
            if t.get("id") == task_id:
                desc = t.get("description", "")
                return f"{task_id}: {desc[:120].strip()}"
    for line in prompt.splitlines():
        line = line.strip()
        if line and not line.startswith("<!--") and not line.startswith("["):
            return line[:120]
    return f"{role} task execution"


def _start_task_routes(
    self: AgentOrchestrator,
    task_id: str | None,
    role: str,
    effective_routes: list[Any],
    ollama_candidates: list[str] | None = None,
) -> dict[str, Any]:
    """Return the task's contract failures, keep the first route planned for it
    in this run (retries, escalation and firefighting count against it) and
    record the routes this call selected."""
    if not task_id:
        return {}
    model_calls.record_task_routes(
        self, task_id, role, effective_routes, ollama_candidates
    )
    if role.startswith("developer_") and effective_routes:
        run_id = self.state.get("run_id")
        firsts = self.state.setdefault("task_first_routes", {})
        existing = firsts.get(task_id)
        if not isinstance(existing, list) or existing[:1] != [run_id]:
            backend, model = effective_routes[0]
            firsts[task_id] = [run_id, role, backend, model, time.time()]
    return self.state.setdefault("task_contract_failures", {}).setdefault(task_id, {})


def call_role_model_routes(
    self: AgentOrchestrator,
    role: str,
    prompt: str,
    system_prompt: str | None = None,
    image_paths: list[str] | None = None,
    response_validator: Callable[[str], bool] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str | None:
    return model_calls.call_role_model_routes(
        self,
        role,
        prompt,
        system_prompt,
        image_paths,
        response_validator,
        response_schema,
    )


def validate_routed_response(
    self: AgentOrchestrator,
    role: str,
    response: str,
    response_schema: dict[str, Any] | None = None,
) -> None:
    if response_schema is not None:
        return
    if role not in {"architect", "reviewer"}:
        return
    if self.state.get("state") not in {"REVIEWING_PLAN", "REVIEWING_CODE"}:
        return
    first_line = next(
        (
            line.strip().upper().strip("[]*")
            for line in response.splitlines()
            if line.strip()
        ),
        "",
    )
    if role == "architect":
        valid = first_line in {
            "PLAN_STATUS: APPROVED",
            "PLAN_STATUS: REJECTED",
            "APPROVED",
            "REJECTED",
        }
    else:
        valid = first_line.startswith("APPROVED") or first_line.startswith("REJECTED")
    if not valid:
        raise ResponseContractError(f"{role} response omitted required status field")


def call_agent(
    self: AgentOrchestrator,
    role: str,
    prompt: str,
    system_prompt: str | None = None,
    image_paths: list[str] | None = None,
    response_validator: Callable[[str], bool] | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    if self.state.get("state") == "IMPLEMENTING" and role.startswith("developer"):
        self.prepare_implementation()
    backend = self._start_agent_call(role)
    log.log_info(f"Requesting Agent '{role}' (Backend: {backend})...")

    system_prompt = system_prompt_for(self, role, system_prompt)

    routed = self.call_role_model_routes(
        role,
        prompt,
        system_prompt,
        image_paths,
        response_validator,
        response_schema,
    )
    if routed is not None:
        return routed
    result = model_calls.call_role_model_routes(
        self,
        role,
        prompt,
        system_prompt,
        image_paths,
        response_validator,
        response_schema,
        routes=model_calls.configured_backend_routes(self, role, backend),
    )
    if result is None:
        raise RuntimeError(f"No model route answered for role {role!r}.")
    return result
