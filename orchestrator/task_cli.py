"""The `task` command: one routed, text-only model call for an external pipeline.

It runs the configured routes through the same router as the workflow
(`call_role_model_routes`) and prints the reply. It reads the project config but
creates or changes no state, config, status, usage log, role memory or score (#222).
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path

from orchestrator.core import doctor
from orchestrator.core.backends import InputContextExceeded
from orchestrator.core.cloud_routing import ModelDiscoveryError
from orchestrator.core.local_resources import LocalResourceBusy
from orchestrator.core.state import (
    REVIEW_ROLES,
    ModelCallCancelled,
    describe_error,
    log_error,
)

# Exit code for "no model ran", so the caller may safely use its own model.
NO_MODEL_RAN = 3
FAILED = 1


class _TaskFailure(Exception):

    def __init__(self, reason: str, code: int = FAILED):
        super().__init__(reason)
        self.reason = reason
        self.code = code


def _load_config(orchestrator) -> dict:
    if not orchestrator.config_path.exists():
        raise _TaskFailure(
            "Project not initialized: run task from the directory (and branch) "
            "where init ran; the config is read from there."
        )
    try:
        return doctor.load_config(orchestrator.config_path)
    except (OSError, ValueError) as error:  # JSONDecodeError is a ValueError
        raise _TaskFailure(
            f"Cannot read {orchestrator.config_path}: {error}"
        ) from error


def _read_prompt(path: str) -> str:
    try:
        prompt = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise _TaskFailure(f"Cannot read the prompt file {path}: {error}") from error
    if not prompt.strip():
        raise _TaskFailure(f"The prompt file {path} is empty.")
    return prompt


def _check_role(role: str, config: dict) -> None:
    if role.startswith("developer"):
        raise _TaskFailure(
            "task does not write files yet; developer roles answer with file blocks."
        )
    if role in REVIEW_ROLES:
        raise _TaskFailure(
            "architect and reviewer never accept a local answer and pause for the "
            "owner, which a single task cannot do."
        )
    if role not in config.get("role_model_routes", {}):
        raise _TaskFailure(f"Unknown role: {role}")


def _counts_as_inference(error) -> bool:
    """Whether a finished call means a model actually ran."""
    if isinstance(error, (InputContextExceeded, ModelDiscoveryError)):
        return False
    if isinstance(error, LocalResourceBusy):
        return bool(getattr(error, "inference_attempts", 0))
    return True


def _prepare(orchestrator, args) -> tuple[str, list[str]]:
    """Validate the input and make `orchestrator` a stateless one-call runner.

    Returns the prompt and the list that collects the backends that ran a model."""
    config = _load_config(orchestrator)
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        raise _TaskFailure(f"The workspace {args.workspace} is not a directory.")
    prompt = _read_prompt(args.prompt_file)
    _check_role(args.role, config)

    ran: list[str] = []

    def recorder(
        role, backend, model, prompt, system_prompt, output, started, images, error=None
    ):
        # Usage and training logs stay unwritten: the weight review reads the usage
        # log, and #222 requires that `task` never touches staff scores.
        if _counts_as_inference(error):
            ran.append(backend)

    # `task` cannot write route failures, cooldowns or router counts into the
    # project state (#222), so the instance gets a throwaway state and no saves.
    orchestrator.config = {**config, "use_worktree": False}
    orchestrator.workspace = workspace
    orchestrator.state = {}
    orchestrator.save_state = lambda: None
    orchestrator.shows_local_model_activity = False
    orchestrator._last_delivery = None
    orchestrator._record_usage = recorder
    return prompt, ran


def _run(orchestrator, role: str, prompt: str) -> tuple[str, str, str | None]:
    # Not `call_agent`: it falls back to the role's default backend and reads
    # role memory, neither of which a configured-route-only task may do.
    result = orchestrator.call_role_model_routes(role, prompt)
    if result is None:
        raise _TaskFailure(f"No model route is configured for {role}.", NO_MODEL_RAN)
    _, backend, model = orchestrator._last_delivery
    return result, backend, model


def _report(payload: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    elif payload["status"] == "ok":
        print(payload["result"])
    else:
        with contextlib.redirect_stdout(sys.stderr):
            log_error(payload["reason"])


def run_task(orchestrator, args) -> int:
    payload = {
        "status": "failed",
        "backend": None,
        "model": None,
        "result": None,
        "files_changed": [],
        "reason": None,
    }
    code = 0
    ran: list[str] = []
    # Every log line goes to stderr so stdout carries only the answer.
    with contextlib.redirect_stdout(sys.stderr):
        try:
            prompt, ran = _prepare(orchestrator, args)
            result, backend, model = _run(orchestrator, args.role, prompt)
            payload.update(
                status="ok", backend=backend, model=model, result=result, reason=None
            )
        except _TaskFailure as failure:
            payload["reason"], code = failure.reason, failure.code
        except (Exception, ModelCallCancelled) as error:  # noqa: BLE001 - reported below
            # Not swallowed: the reason and the exit code reach the caller.
            payload["reason"] = describe_error(error)
            code = FAILED if ran else NO_MODEL_RAN
    _report(payload, args.json)
    return code
