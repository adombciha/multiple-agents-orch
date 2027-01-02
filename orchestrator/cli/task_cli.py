"""The `task` command: one routed model call for an external pipeline.

It runs the configured routes through the same router as the workflow
(`call_role_model_routes`) and prints the reply. It reads the project config but
creates or changes no state, config, status, usage log, role memory or score (#222).

Without `--target` the call is text only and changes no file. With `--target` (a
relative file, repeatable) the reply must hold `FILE_START` / `FILE_EDIT_START`
blocks for those files only. Every block is validated by a dry run, inside the
router's contract retry, before anything is written; if the real write then fails
the targets are restored from byte backups. Known limit: parent directories that
the write created for a new target are not removed on restore.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from orchestrator.backends.cloud_routing import ModelDiscoveryError
from orchestrator.backends.local_resources import LocalResourceBusy
from orchestrator.backends.model_calls import REVIEW_ROLES
from orchestrator.backends.ollama_client import InputContextExceeded
from orchestrator.core import doctor
from orchestrator.core.errors import ModelCallCancelled, ResponseContractError
from orchestrator.core.log import describe_error, log_error
from orchestrator.core.runlock import RunLock
from orchestrator.core.types import OrchestratorConfig

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

# Exit code for "no model ran", so the caller may safely use its own model.
NO_MODEL_RAN = 3
FAILED = 1


class _TaskFailure(Exception):

    def __init__(self, reason: str, code: int = FAILED):
        super().__init__(reason)
        self.reason = reason
        self.code = code


def _load_config(orchestrator: AgentOrchestrator) -> dict[str, Any]:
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


def _check_role(role: str, config: Mapping[str, Any], has_targets: bool) -> None:
    if role.startswith("developer") and not has_targets:
        raise _TaskFailure("developer roles change files: pass --target")
    if role in REVIEW_ROLES:
        raise _TaskFailure(
            "architect and reviewer never accept a local answer and pause for the "
            "owner, which a single task cannot do."
        )
    if role not in config.get("role_model_routes", {}):
        raise _TaskFailure(f"Unknown role: {role}")


def _counts_as_inference(error: BaseException | None) -> bool:
    """Whether a finished call means a model actually ran."""
    if isinstance(error, (InputContextExceeded, ModelDiscoveryError)):
        return False
    if isinstance(error, LocalResourceBusy):
        return bool(getattr(error, "inference_attempts", 0))
    return True


def _check_targets(workspace: Path, ai_dir: Path, targets: Iterable[str]) -> list[str]:
    """Normalized, deduplicated targets; each must be a safe file path in `workspace`."""
    protected = ai_dir.resolve()
    checked = []
    for raw in targets:
        path = Path(raw)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise _TaskFailure(f"Unsafe --target {raw!r}: use a relative path.")
        full = workspace / path
        resolved = full.resolve()
        if resolved != full:
            raise _TaskFailure(f"Unsafe --target {raw!r}: it goes through a symlink.")
        if resolved.is_dir():
            raise _TaskFailure(f"The --target {raw!r} is a directory.")
        # Every .ai-company* folder (this run's, other runs', the archive) holds orchestrator data.
        in_orchestrator_dir = any(
            part.startswith(".ai-company") for part in path.parts[:-1]
        )
        if (
            in_orchestrator_dir
            or resolved == protected
            or protected in resolved.parents
        ):
            raise _TaskFailure(
                f"The --target {raw!r} is inside an orchestrator folder."
            )
        checked.append(str(path))
    return list(dict.fromkeys(checked))


def _refuse_if_locked(workspace: Path, project: Path, ai_dir: Path) -> None:
    overlaps = (
        workspace == project
        or project in workspace.parents
        or workspace in project.parents
    )
    if overlaps and RunLock.read_holder(ai_dir) is not None:
        raise _TaskFailure(
            "A workflow run holds the execution lock and --workspace overlaps the "
            "project; file changes would collide with it."
        )


def _make_inference_recorder(ran: list[str]) -> Callable[..., None]:
    def recorder(
        role: str,
        backend: str,
        model: str | None,
        prompt: str,
        system_prompt: str | None,
        output: str | None,
        started: float,
        images: list[str] | None,
        error: BaseException | None = None,
    ) -> None:
        # Usage and training logs stay unwritten: the weight review reads the usage
        # log, and #222 requires that `task` never touches staff scores.
        if _counts_as_inference(error):
            ran.append(backend)

    return recorder


def _prepare(
    orchestrator: AgentOrchestrator, args: argparse.Namespace
) -> tuple[str, list[str], list[str], Callable[[], None]]:
    """Validate the input and make `orchestrator` a stateless one-call runner.

    Returns the prompt, the list that collects the backends that ran a model, the
    checked targets and a guard that refuses file changes while a workflow collides."""
    config = _load_config(orchestrator)
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        raise _TaskFailure(f"The workspace {args.workspace} is not a directory.")
    prompt = _read_prompt(args.prompt_file)
    raw_targets = args.target or []
    _check_role(args.role, config, bool(raw_targets))
    project, ai_dir = orchestrator.workspace.resolve(), orchestrator.ai_dir
    targets = _check_targets(workspace, ai_dir, raw_targets)

    def guard() -> None:
        if targets:
            _refuse_if_locked(workspace, project, ai_dir)

    guard()
    ran: list[str] = []
    recorder = _make_inference_recorder(ran)

    # `task` cannot write route failures, cooldowns or router counts into the
    # project state (#222), so the instance gets a throwaway state and no saves.
    orchestrator.config = cast(OrchestratorConfig, {**config, "use_worktree": False})
    orchestrator.workspace = workspace
    orchestrator.state = {}
    setattr(orchestrator, "save_state", lambda: None)
    setattr(orchestrator, "shows_local_model_activity", False)
    setattr(orchestrator, "_last_delivery", None)
    setattr(orchestrator, "_record_usage", recorder)
    return prompt, ran, targets, guard


def _run(
    orchestrator: AgentOrchestrator, role: str, prompt: str
) -> tuple[str, str, str | None]:
    # Not `call_agent`: it falls back to the role's default backend and reads
    # role memory, neither of which a configured-route-only task may do.
    result = orchestrator.call_role_model_routes(role, prompt)
    if result is None:
        raise _TaskFailure(f"No model route is configured for {role}.", NO_MODEL_RAN)
    last_delivery: tuple[str, str, str | None] = getattr(orchestrator, "_last_delivery")
    _, backend, model = last_delivery
    return result, backend, model


def _file_prompt(prompt: str, targets: list[str]) -> str:
    return (
        f"{prompt}\n\nReturn the changes only as file blocks, only for these files: "
        f"{', '.join(targets)}.\n"
        "Whole file: [FILE_START: path] ... [FILE_END: path]\n"
        "Edit: [FILE_EDIT_START: path], then [OLD] with text copied exactly once "
        "from the current file, then [NEW] with its replacement, then "
        "[FILE_EDIT_END: path]\n"
        "Do not edit files directly."
    )


def _block_validator(
    orchestrator: AgentOrchestrator, targets: list[str]
) -> Callable[[str], bool]:
    def validate(reply: str) -> bool:
        errors: list[str] = []
        files = orchestrator.parse_and_write_files(
            reply,
            targets,
            dry_run=True,
            allow_markdown_heading_changes=True,
            validation_errors=errors,
        )
        if errors or not files:
            raise ResponseContractError(
                "; ".join(errors) or "The reply has no file blocks for the targets."
            )
        return True

    return validate


def _restore(workspace: Path, originals: dict[str, bytes | None]) -> None:
    for name, data in originals.items():
        path = workspace / name
        if data is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(data)


def _write_or_restore(
    orchestrator: AgentOrchestrator, reply: str, targets: list[str]
) -> list[str]:
    workspace = orchestrator.workspace
    originals = {
        name: (workspace / name).read_bytes() if (workspace / name).is_file() else None
        for name in targets
    }
    errors: list[str] = []
    try:
        written = orchestrator.parse_and_write_files(
            reply,
            targets,
            allow_markdown_heading_changes=True,
            validation_errors=errors,
        )
    except BaseException:
        _restore(workspace, originals)
        raise
    if errors or not written:
        _restore(workspace, originals)
        raise _TaskFailure(
            "; ".join(errors) or "The reply wrote no file; the targets were restored."
        )
    return written


def _run_files(
    orchestrator: AgentOrchestrator,
    role: str,
    prompt: str,
    targets: list[str],
    guard: Callable[[], None],
) -> tuple[str, str, str | None, list[str]]:
    result = orchestrator.call_role_model_routes(
        role,
        _file_prompt(prompt, targets),
        response_validator=_block_validator(orchestrator, targets),
    )
    if result is None:
        raise _TaskFailure(f"No model route is configured for {role}.", NO_MODEL_RAN)
    last_delivery: tuple[str, str, str | None] = getattr(orchestrator, "_last_delivery")
    _, backend, model = last_delivery
    guard()  # a workflow may have started during the model call
    return result, backend, model, _write_or_restore(orchestrator, result, targets)


def _report(payload: Mapping[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    elif payload["status"] == "ok":
        print(payload["result"])
    else:
        with contextlib.redirect_stdout(sys.stderr):
            log_error(payload["reason"])


def run_task(orchestrator: AgentOrchestrator, args: argparse.Namespace) -> int:
    payload: dict[str, Any] = {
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
            prompt, ran, targets, guard = _prepare(orchestrator, args)
            if targets:
                result, backend, model, written = _run_files(
                    orchestrator, args.role, prompt, targets, guard
                )
                payload["files_changed"] = written
            else:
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
