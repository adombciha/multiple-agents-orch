"""Run initialization, request archival, state reset, and Ollama probe helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, cast

import requests

from orchestrator.backends import ollama_endpoint
from orchestrator.core.log import log_error, log_info, log_success
from orchestrator.core.state import AgentOrchestrator
from orchestrator.core.types import RunState
from orchestrator.memory import role_memory

REFERENCE_BLOCK_START = (
    "<!-- REFERENCE-ONLY:START (context, not a file to create or edit) -->"
)
REFERENCE_BLOCK_END = "<!-- REFERENCE-ONLY:END -->"


def inline_referenced_markdown(prompt: str, workspace: Path) -> str:
    """Some backends in manager/planning calls only ever see the
    prompt text, not the filesystem -- a path mentioned in the prompt is just
    words to them. If the prompt references an existing .md file by relative
    path, append that file's actual content so every backend sees it, not
    just the ones with their own file-reading tools.

    The appended content is wrapped in REFERENCE_BLOCK_START/END markers.
    References are masked outside those markers so DEVELOPING_PLAN does not
    mistake background documents for edit targets. Paths on an explicit
    "Target files:" line remain visible to the planner."""
    # Mirrors REQUEST_FILE_PATTERN (limited to .md): non-ASCII segments are
    # allowed only after a "/"; a top-level 說明.md stays undetected.
    pattern = re.compile(r"[A-Za-z0-9_.\-/]+(?:/[\w.\-]+?)*\.md(?![A-Za-z0-9_])")
    referenced = []
    for name in pattern.findall(prompt):
        path = Path(name)
        if path.is_absolute():
            continue
        resolved = (workspace / path).resolve()
        if workspace != resolved and workspace not in resolved.parents:
            continue
        if resolved.is_file() and resolved not in referenced:
            referenced.append(resolved)
    if not referenced:
        return prompt

    def _mask(match: re.Match[str]) -> str:
        line_start = prompt.rfind("\n", 0, match.start()) + 1
        if re.match(r"\s*Target files\s*:", prompt[line_start : match.start()], re.I):
            return match.group(0)
        path = Path(match.group(0))
        resolved = (workspace / path).resolve()
        return (
            f"'{resolved.stem}' (see reference material below)"
            if resolved in referenced
            else match.group(0)
        )

    masked_prompt = pattern.sub(_mask, prompt)
    appended = f"\n\n{REFERENCE_BLOCK_START}\nReferenced file contents (inlined automatically so every backend can see them; this block is context, and edit targets are identified outside it):\n"
    for path in referenced:
        appended += f"\n## {path.relative_to(workspace)}\n\n{path.read_text(encoding='utf-8')}\n"
    appended += f"\n{REFERENCE_BLOCK_END}\n"
    return masked_prompt + appended


RESET_DROPPED_STATE_KEYS = (
    "acceptance_criteria",
    "acceptance_verification",
    "acceptance_history",
    "acceptance_delivery",
    "delivered_backends",
    "task_deliveries",
    "task_first_routes",
    "task_last_routes",
    "review_verdicts",
    "qa_verdicts",
    "delivery_artifacts_prepared",
    "changelog_written",
    "test_run",
    "reviewed_files",
    "context_reassignments",
)


def _remove_previous_reviews(orchestrator: AgentOrchestrator) -> None:
    """Drop the previous attempt's verdicts so the next one cannot read them."""
    for path in (
        orchestrator.reviewer_output_path,
        orchestrator.reviewer_output_json_path,
        orchestrator.plan_review_path,
        orchestrator.plan_review_json_path,
    ):
        path.unlink(missing_ok=True)


def clear_run_state(
    orchestrator: AgentOrchestrator,
    target_state: str,
    *,
    discard_worktree: bool = False,
    reason: str,
) -> None:
    """Shared by `reset` and `reject`: wipe revision and re-plan counters, staffing,
    any pending owner pause and the worktree so a run starts over from `target_state`.
    Keeps the request prompt; callers decide whether to clear it.
    `reason` ("reject" or "reset") decides the recorded outcome; only a reject
    starts a new attempt number."""
    if (
        orchestrator.cleanup_worktree(
            merge=False, **({"discard": True} if discard_worktree else {})
        )
        is False
    ):
        raise RuntimeError("Git worktree cleanup failed; run state was preserved.")
    _remove_previous_reviews(orchestrator)
    role_memory.record_outcome(orchestrator, orchestrator.state, reason)
    if reason == "reject":
        orchestrator.state["run_attempt"] = (
            int(orchestrator.state.get("run_attempt", 1)) + 1
        )
    orchestrator.clear_pause_request()
    orchestrator.state["state"] = target_state
    _reset_run_fields(orchestrator)


def _reset_run_fields(orchestrator: AgentOrchestrator) -> None:
    orchestrator.state["plan_revisions"] = 0
    orchestrator.state["code_revisions"] = 0
    orchestrator.state["plan_escalations"] = 0
    orchestrator.state["model_tier_indices"] = {
        "developer": 0,
        "reviewer": 0,
        "manager": 0,
        "qa": 0,
    }
    orchestrator.state["specialists"] = []
    orchestrator.state["staffing"] = {}
    orchestrator.state["worker_assignments"] = {}
    orchestrator.state["last_developer_role"] = "developer_senior"
    orchestrator.state["last_qa_level"] = "senior"
    orchestrator.state["developer_promotions"] = {}
    orchestrator.state["task_developer_promotions"] = {}
    orchestrator.state["task_backend_overrides"] = {}
    now = time.time()
    raw_exhausted = orchestrator.state.get("quota_exhausted_backends")
    orchestrator.state["quota_exhausted_backends"] = (
        {
            backend: until
            for backend, until in raw_exhausted.items()
            if isinstance(until, (int, float))
            and not isinstance(until, bool)
            and until > now
        }
        if isinstance(raw_exhausted, dict)
        else {}
    )
    orchestrator.state["failed_model_routes"] = []
    orchestrator.state["qa_failed_model_routes"] = []
    orchestrator.state["task_failed_model_routes"] = {}
    orchestrator.state["task_contract_failures"] = {}
    orchestrator.state["task_developer_calls"] = {}
    orchestrator.state["task_error_signatures"] = {}
    orchestrator.state["tasks"] = []
    orchestrator.state["active_task_id"] = None
    orchestrator.state.pop("pending_plan_feedback", None)
    orchestrator.state.pop("implementation_approval", None)
    orchestrator.state.pop("implementation_approval_history", None)
    orchestrator.state.pop("existing_changes_acceptance", None)
    orchestrator.state.pop("owner_acceptance_preview", None)
    orchestrator.state.pop("owner_acceptance_pending", None)
    orchestrator.state.pop("human_review_kind", None)
    for key in RESET_DROPPED_STATE_KEYS:
        cast(dict[str, Any], orchestrator.state).pop(key, None)


def _start_blocker(
    orchestrator: AgentOrchestrator, previous_state: Mapping[str, Any]
) -> str | None:
    """Why the previous run must be kept, or None when it may be archived."""
    state = previous_state.get("state")
    if state == "COMPLETED" and orchestrator._completed_run_needs_preservation(
        previous_state
    ):
        return "The completed workflow has not been delivered; its artifacts were preserved."
    if state not in {"COMPLETED", "FAILED"}:
        return (
            f"Cannot start a new task while workflow is in progress ({state}). "
            "Use 'pause' to request a safe pause, then 'reject' or 'reset'."
        )
    return None


def can_start_request(orchestrator: AgentOrchestrator) -> str | None:
    """Read-only preview of the start checks: unlike load_config_and_state, it never
    rewrites state.json."""
    if not orchestrator.state_path.exists():
        return None
    try:
        previous = json.loads(orchestrator.state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "Cannot read workflow state."
    if not isinstance(previous, dict):
        return "Workflow state is invalid."
    if previous.get("state") == "PLANNING" and not orchestrator.request_path.exists():
        return None
    return _start_blocker(orchestrator, previous)


def archive_previous_run(orchestrator: AgentOrchestrator) -> bool:
    if not orchestrator.state_path.exists():
        return True

    try:
        previous_state = json.loads(orchestrator.state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        log_error("Cannot read workflow state; existing artifacts were preserved.")
        return False

    if not isinstance(previous_state, dict):
        log_error("Workflow state is invalid; existing artifacts were preserved.")
        return False

    if (
        previous_state.get("state") == "PLANNING"
        and not orchestrator.request_path.exists()
    ):
        return True
    blocker = _start_blocker(orchestrator, previous_state)
    if blocker:
        log_error(blocker)
        return False

    worktree = orchestrator.ai_dir / "worktree"
    if worktree.exists() or worktree.is_symlink():
        try:
            if (
                worktree.is_symlink()
                or not orchestrator.has_git
                or not orchestrator.config.get("use_worktree", True)
            ):
                raise RuntimeError("Existing worktree cannot be safely cleaned.")
            if (
                orchestrator._checked_git_output(
                    ["symbolic-ref", "--short", "HEAD"], worktree
                ).strip()
                != "ai-feature-branch"
            ):
                raise RuntimeError("Existing worktree belongs to another branch.")
            if orchestrator._checked_git_output(
                ["status", "--porcelain", "--untracked-files=all"], worktree
            ).strip():
                raise RuntimeError(
                    "Existing worktree has uncommitted files; use explicit reset to back it up and clear it."
                )
            orchestrator._checked_git_output(
                [
                    "merge-base",
                    "--is-ancestor",
                    "ai-feature-branch",
                    orchestrator.base_branch,
                ],
                orchestrator.workspace,
            )
        except (OSError, RuntimeError) as error:
            log_error(f"Cannot archive/start before worktree cleanup: {error}")
            return False

    role_memory.record_outcome(orchestrator, previous_state, "start")
    existing = [path for path in _run_artifacts(orchestrator) if path.exists()]
    if not existing:
        return True
    return _archive_run_files(orchestrator, existing)


def _run_artifacts(orchestrator: AgentOrchestrator) -> list[Path]:
    """The files `start` archives from the previous run."""
    return [
        orchestrator.state_path,
        orchestrator.request_path,
        orchestrator.requirements_json_path,
        orchestrator.requirements_path,
        orchestrator.plan_path,
        orchestrator.action_items_path,
        orchestrator.agent_context_path,
        orchestrator.final_report_path,
        orchestrator.human_report_path,
        orchestrator.qa_report_path,
        orchestrator.reviewer_output_path,
        orchestrator.plan_review_path,
        orchestrator.developer_output_path,
        orchestrator.specialist_review_path,
        orchestrator.meeting_memory_path,
        orchestrator.test_results_path,
    ]


def _archive_run_files(orchestrator: AgentOrchestrator, existing: list[Path]) -> bool:
    try:
        hashes = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in existing
        }
        archive_root = orchestrator.workspace / ".ai-company-archive"
        if archive_root.is_symlink() or any(path.is_symlink() for path in existing):
            raise RuntimeError("Archive paths must not be symlinks.")
        archive_root.mkdir(exist_ok=True)
        identity = hashlib.sha256(
            json.dumps(hashes, sort_keys=True).encode()
        ).hexdigest()
        archive_dir = archive_root / ("run-" + identity)
        if archive_dir.exists():
            if archive_dir.is_symlink() or any(
                hashlib.sha256((archive_dir / name).read_bytes()).hexdigest() != digest
                for name, digest in hashes.items()
            ):
                raise RuntimeError(
                    "Existing workflow archive is incomplete or changed."
                )
        else:
            with tempfile.TemporaryDirectory(
                prefix=".archive-", dir=archive_root
            ) as temporary:
                for source in existing:
                    shutil.copy2(source, Path(temporary) / source.name)
                if any(
                    hashlib.sha256((Path(temporary) / name).read_bytes()).hexdigest()
                    != digest
                    for name, digest in hashes.items()
                ):
                    raise RuntimeError(
                        "Workflow changed during archive; original artifacts preserved."
                    )
                os.replace(temporary, archive_dir)
        log_info(f"Archived previous workflow reports and state to {archive_dir}")
        return True
    except (OSError, RuntimeError) as error:
        log_error(f"Could not archive workflow; original artifacts preserved: {error}")
        return False


def ollama_available(url: str) -> bool:
    return ollama_endpoint.available(url)


def configure_ollama(orchestrator: AgentOrchestrator) -> None:
    # A long-lived process (GUI) must probe again, not trust the last run's endpoint.
    ollama_endpoint.invalidate(orchestrator)
    try:
        url = ollama_endpoint.resolve(orchestrator)
        reachable = orchestrator.config.get(
            "ollama_url", "auto"
        ) == "auto" or ollama_available(url)
    except requests.ConnectionError:
        reachable = False
    if reachable:
        log_success(f"Ollama is available at {url}")
    else:
        log_error(
            "No Ollama endpoint detected. Start Ollama locally or on the Windows host before running a task."
        )
    orchestrator.state["ollama_reachable"] = reachable
    orchestrator.save_state()


def new_run_state(
    *,
    image_paths: Iterable[str] = (),
    research: bool = False,
    ollama_reachable: bool = True,
) -> RunState:
    """The fresh PLANNING state shared by the CLI `start` and the GUI new task."""
    return {
        "state": "PLANNING",
        "plan_revisions": 0,
        "code_revisions": 0,
        "model_tier_indices": {
            "developer": 0,
            "reviewer": 0,
            "manager": 0,
            "qa": 0,
        },
        "tasks": [],
        "specialists": [],
        "staffing": {},
        "worker_assignments": {},
        "last_developer_role": "developer_senior",
        "last_qa_level": "senior",
        "developer_promotions": {},
        "task_developer_promotions": {},
        "task_backend_overrides": {},
        "quota_exhausted_backends": {},
        "failed_model_routes": [],
        "qa_failed_model_routes": [],
        "task_failed_model_routes": {},
        "task_contract_failures": {},
        "task_developer_calls": {},
        "task_error_signatures": {},
        "visual_image_paths": list(image_paths),
        "workflow_mode": "research" if research else "delivery",
        "research_roles": ["sales", "ra"] if research else [],
        "ollama_reachable": ollama_reachable,
        "run_id": uuid.uuid4().hex,
        "run_attempt": 1,
    }


def _active_run_blocks_start(orchestrator: AgentOrchestrator) -> bool:
    if not orchestrator.state_path.exists():
        return False
    try:
        orchestrator.load_config_and_state()
    except (FileNotFoundError, json.JSONDecodeError) as error:
        log_error(f"Cannot safely start a new run: {error}")
        return True
    state = orchestrator.state.get("state")
    delivery = orchestrator.state.get("delivery", {})
    if state not in {"COMPLETED", "FAILED"} and orchestrator.request_path.exists():
        log_error(
            f"A workflow is already active in state {state}; continue or review it before starting another task."
        )
        return True
    if state == "COMPLETED" and not delivery.get("delivered", False):
        log_error(
            "The completed workflow still has undelivered work; deliver or reject it before starting another task."
        )
        return True
    return False


def _validated_image_paths(
    orchestrator: AgentOrchestrator, image_args: Iterable[str | Path]
) -> list[str] | None:
    allowed_image_suffixes = {".png", ".jpg", ".jpeg", ".webp"}
    max_image_bytes = orchestrator.config.get(
        "max_visual_image_bytes", 10 * 1024 * 1024
    )
    image_paths = []
    for path in map(Path, image_args):
        if (
            not path.is_file()
            or path.suffix.lower() not in allowed_image_suffixes
            or path.stat().st_size > max_image_bytes
        ):
            log_error(
                f"Each --image must be a PNG, JPEG, or WebP file no larger than {max_image_bytes // 1024 // 1024}MB."
            )
            return None
        image_paths.append(str(path.resolve()))
    return image_paths


def start_request(
    orchestrator: AgentOrchestrator,
    text: str,
    *,
    image_args: Iterable[str | Path] = (),
    research: bool = False,
) -> bool:
    """The one entry point for a new request (`start` and `brain enforce`)."""
    if _active_run_blocks_start(orchestrator):
        return False
    try:
        if not archive_previous_run(orchestrator):
            return False
        orchestrator.clear_run_artifacts()
        orchestrator.init_project()
    except (RuntimeError, OSError) as error:
        log_error(str(error))
        return False
    orchestrator.load_config_and_state()
    configure_ollama(orchestrator)
    ollama_reachable = orchestrator.state.get("ollama_reachable", True)
    image_paths = _validated_image_paths(orchestrator, image_args)
    if image_paths is None:
        return False

    # Save request prompt, auto-inlining any referenced .md files
    full_prompt = inline_referenced_markdown(text, orchestrator.workspace)
    with open(orchestrator.request_path, "w", encoding="utf-8") as f:
        f.write(full_prompt)
    log_success(f"Saved request to {orchestrator.request_path}")

    # Reset state to PLANNING
    orchestrator.state = new_run_state(
        image_paths=image_paths,
        research=research,
        ollama_reachable=ollama_reachable,
    )
    orchestrator.save_state()
    log_success(
        "Orchestrator initialized and ready to run. Run 'python3 orchestrator.py run' to execute."
    )
    return True
