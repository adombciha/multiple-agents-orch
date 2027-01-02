from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from orchestrator.backends import agy_retry, model_router, ollama_client, vendor_quota
from orchestrator.core.errors import ResponseContractError

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

AGY_MODEL_ALIASES = {
    "gemini-3.5-flash": "auto:gemini-neon-medium",
    "gemini-3.1-pro": "Gemini 3.1 Pro (Low)",
    "gpt-oss-120b": "GPT-OSS 120B (Medium)",
    "gemini-3.8-flash-medium": "Gemini 3.8 Flash (Medium)",
}

_agy_models_cache: tuple[float, tuple[str, ...]] | None = None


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
    from orchestrator.backends.cloud_routing import (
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


def get_backend(orchestrator: AgentOrchestrator, role: str) -> str:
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


def get_active_model_for_role(
    orchestrator: AgentOrchestrator, role: str, backend: str
) -> str | None:
    if backend == "ollama":
        candidates = ollama_client.ollama_auto_candidates(
            orchestrator, role, force_refresh=True
        )
        if not candidates:
            return None
        ranked = model_router.route_ollama_model_with_router(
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


def call_codex(
    orchestrator: AgentOrchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
) -> str:
    from orchestrator.backends.cloud_routing import (
        codex_model_allowed_for_role,
        select_codex_model,
    )
    from orchestrator.core.log import log_info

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


def agy_contract_error(
    orchestrator: AgentOrchestrator, message: str, output: str
) -> ResponseContractError:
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


def run_agy_stream(
    cmd: Sequence[str], **kwargs: Any
) -> subprocess.CompletedProcess[str]:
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


def _feed_stdin(
    process: subprocess.Popen[str], text: str | None, stop: Callable[[], None]
) -> None:
    """Write the whole prompt and close stdin from a thread.

    communicate() only writes input passed on its first call, so a prompt larger
    than the pipe buffer was cut off when the 1 s poll timed out (issue #48).
    """
    stdin: Any = process.stdin
    if stdin is None:
        return
    # Encode in the caller's thread: an encoding error must reach the caller, not
    # leave the CLI running on an empty prompt. Strict on purpose: only CLI output is
    # decoded leniently; a lossy prompt must never reach the CLI.
    try:
        data = text.encode(stdin.encoding) if text else b""
    except UnicodeError:
        stop()  # never let the CLI run on a missing or partial prompt
        raise
    pipe, process.stdin = stdin, None  # keep communicate() from closing it

    def write() -> None:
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
    cmd: Sequence[str],
    *,
    input: str | None = None,
    stdin: IO[str] | int | None = None,
    cwd: str | Path,
    timeout: int | float = 1800,
    exit_grace: int | float = 5,
    stream_result: bool = False,
    orchestrator: AgentOrchestrator | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Bound CLI shutdown after a complete result, without accepting partial output."""
    from orchestrator.core.log import log_warning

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

    def stop() -> None:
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
        setattr(orchestrator, "_active_model_call", True)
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
            setattr(orchestrator, "_active_model_call", False)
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
def agy_task_policy(
    orchestrator: AgentOrchestrator, role: str, mode: str, structured: bool
) -> Iterator[Path]:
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


def _agy_final_response(
    orchestrator: AgentOrchestrator,
    result: subprocess.CompletedProcess[str],
    response_schema: dict[str, Any] | None,
) -> str:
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
                response_text = final.get("response")
                if isinstance(response_text, str):
                    if not response_text.strip():
                        raise ResponseContractError(
                            "agy CLI output contract failed: SUCCESS with an empty final response. "
                            "Inspect the AGY CLI log for denied tool confirmations or an interrupted turn."
                        )
                    return response_text
            raise RuntimeError(f"agy CLI returned unsuccessful result: {final}")
    raise RuntimeError("agy CLI returned no result event")


def _invoke_agy_stream(
    orchestrator: AgentOrchestrator,
    cmd: Sequence[str],
    policy: Path,
    prompt_text: str,
) -> subprocess.CompletedProcess[str]:
    orchestrator.check_model_cancellation()
    orchestrator._agy_call_attempts = getattr(orchestrator, "_agy_call_attempts", 0) + 1
    payload = (
        json.dumps(
            {"event": "user", "message": {"content": prompt_text}},
            ensure_ascii=False,
        )
        + "\n"
    )
    return run_agy_stream(
        cmd,
        orchestrator=orchestrator,
        cwd=orchestrator.agent_workspace(),
        env={"MULTI_AGENTS_POLICY": str(policy)},
        input=payload,
        timeout=1800,
    )


def call_agy(
    orchestrator: AgentOrchestrator,
    prompt: str,
    system_prompt: str | None = None,
    role: str = "developer",
    model: str | None = None,
    response_schema: dict[str, Any] | None = None,
) -> str:
    from orchestrator.backends.cloud_routing import cloud_model_allowed
    from orchestrator.core.log import log_info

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
        from orchestrator.backends.cloud_routing import select_agy_model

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
        result = agy_retry.run_with_denied_tool_retry(
            lambda text: _invoke_agy_stream(orchestrator, cmd, policy, text),
            full_prompt,
            role=role,
            allow_retry=(mode == "plan" or structured),
            response_schema=response_schema,
        )
    return _agy_final_response(orchestrator, result, response_schema)


def token_fallback_model(
    orchestrator: AgentOrchestrator, role: str, error: Exception
) -> str | None:
    from orchestrator.backends.cloud_routing import (
        ModelDiscoveryError,
        cloud_model_allowed,
    )
    from orchestrator.core.log import log_warning

    if isinstance(error, ModelDiscoveryError):
        return None

    message = str(error).lower()
    if not vendor_quota.quota_exhausted(error) and not any(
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


def _effective_developer_role(orchestrator: AgentOrchestrator, role: str) -> str:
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


def escalate_developer_backend(orchestrator: AgentOrchestrator) -> None:
    from orchestrator.core.log import log_warning
    from orchestrator.staff import scoring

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


def _hireable_vendor(orchestrator: AgentOrchestrator, role: str, backend: str) -> bool:
    """A vendor can take over only through a route the role already has (the
    override only reorders routes) and only when its backend is not cooling down."""
    routes = orchestrator.config.get("role_model_routes", {}).get(role, [])
    return (
        backend != "ollama"
        and any(route and route[0] == backend for route in routes)
        and vendor_quota.backend_available(orchestrator, backend)
    )


def _hire_candidates(
    orchestrator: AgentOrchestrator, effective_role: str, task_id: Any
) -> list[tuple[float, str]]:
    from orchestrator.staff import scoring

    failed_routes = orchestrator.state.get("task_failed_model_routes", {}).get(
        task_id, []
    )
    candidates: list[tuple[float, str]] = []
    for candidate_backend in orchestrator.config.get("backend_escalation_path", []):
        if not _hireable_vendor(orchestrator, effective_role, candidate_backend):
            continue
        model = get_active_model_for_role(
            orchestrator, effective_role, candidate_backend
        )
        if f"{candidate_backend}/{model}" in failed_routes:
            continue
        rating = scoring.get_vendor_rating(
            orchestrator.config, candidate_backend, model
        )
        candidates.append((rating, candidate_backend))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates


def maybe_hire_vendor(
    orchestrator: AgentOrchestrator, task: Mapping[str, Any]
) -> str | None:
    """Deterministic firefighting: when internal staff is struggling on a task,
    hand it to the best-rated available vendor from backend_escalation_path.

    Trigger: one retry left before human review, staff trust weight has dropped
    below 0.5, or Ollama itself is unreachable. Returns the hired backend name,
    or None if nothing fired (staff keeps the task).
    """
    from orchestrator.core.log import log_warning
    from orchestrator.staff import scoring

    role = orchestrator.state.get("last_developer_role", "developer_senior")
    effective_role = _effective_developer_role(orchestrator, role)
    if get_backend(orchestrator, effective_role) != "ollama":
        return None
    level = effective_role.rsplit("_", 1)[-1]
    max_revisions = orchestrator.config.get("max_revisions", 2)
    weight = scoring.get_weight(orchestrator.config, "rd", level)
    ollama_down = not orchestrator.state.get("ollama_reachable", True)
    if not (
        int(task.get("revisions", 0)) >= max(0, max_revisions - 1)
        or weight < 0.5
        or ollama_down
    ):
        return None
    task_id: Any = task.get("id")
    for hired_rating, hired_backend in _hire_candidates(
        orchestrator, effective_role, task_id
    ):
        if vendor_quota.check_vendor_quota(orchestrator, hired_backend) is False:
            vendor_quota.mark_backend_quota_exhausted(orchestrator, hired_backend)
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
