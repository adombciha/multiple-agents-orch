import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests

from orchestrator import brain_cli, staff_cli, task_cli
from orchestrator.core import (
    acceptance,
    doctor,
    memory_inject,
    memory_report,
    model_calls,
    ollama_endpoint,
    role_memory,
    scoring,
)
from orchestrator.core.config import DEFAULT_AGY_SELECTOR
from orchestrator.core.errors import DeliveryRepairQueued
from orchestrator.core.log import (
    Colors,
    log_error,
    log_header,
    log_info,
    log_success,
)
from orchestrator.core.state import AgentOrchestrator, delivery_snapshot_id
from orchestrator.core.status import (
    STAGE_LABELS,
    continue_decision,
    next_actions,
    owner_action_target,
    read_snapshot,
    router_status_line,
)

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

    def _mask(match: re.Match) -> str:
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
    orchestrator.state["quota_exhausted_backends"] = {}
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
        orchestrator.state.pop(key, None)


def _start_blocker(orchestrator: AgentOrchestrator, previous_state: dict) -> str | None:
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


def _expand_developer_routes(orchestrator, task_id: str, task: dict, role: str) -> list:
    """The routes a Developer call would select now; asks Ollama and the router."""
    from orchestrator.core import backends

    configured = list(orchestrator.config.get("role_model_routes", {}).get(role, []))
    override = orchestrator.state.get("task_backend_overrides", {}).get(task_id)
    if override:
        configured.sort(key=lambda route: route[0] != override)

    routes = []
    ollama_added = False
    for backend, model in configured:
        if not backends.backend_available(orchestrator, backend):
            continue
        if backend == "ollama":
            if ollama_added:
                continue
            ollama_added = True
            candidates = backends.ollama_auto_candidates(orchestrator, role)
            if orchestrator.config.get("ollama_router_enabled", True):
                ranked = backends.route_ollama_model_with_router(
                    orchestrator,
                    role,
                    candidates,
                    task.get("implementation_scope") or task.get("description", ""),
                )
            else:
                ranked = None
            try:
                limit = max(
                    0, int(orchestrator.config.get("max_ollama_routes_per_call", 2))
                )
            except (TypeError, ValueError):
                limit = 2
            routes.extend(["ollama", item] for item in (ranked or candidates)[:limit])
        else:
            routes.append([backend, model])
    return routes


def _all_available_developer_routes_failed_contract(orchestrator, task_id: str) -> bool:
    from orchestrator.core import backends

    failed = orchestrator.state.get("task_contract_failures", {}).get(task_id, {})
    if not failed:
        return False
    task = next(
        (
            task
            for task in orchestrator.state.get("tasks", [])
            if task.get("id") == task_id
        ),
        {},
    )
    assignment = (
        orchestrator.state.get("worker_assignments", {}).get("rd", {}).get(task_id, "")
    )
    level = (
        assignment.split("-")[1]
        if assignment.count("-") >= 2
        else task.get("rd_level", task.get("assignee_level", "senior"))
    )
    role = f"developer_{level}"
    role = (
        orchestrator.state.get("task_developer_promotions", {})
        .get(task_id, {})
        .get(role, role)
    )
    recorded = model_calls.recorded_task_routes(orchestrator, task_id, role)
    if recorded is None:
        # No call has selected routes for this role and these settings yet.
        routes = _expand_developer_routes(orchestrator, task_id, task, role)
    else:
        routes = [r for r in recorded if backends.backend_available(orchestrator, r[0])]
    available = [f"{backend}/{model}" for backend, model in routes]
    return bool(available) and all(route in failed for route in available)


def clear_task_route_failures(orchestrator, task_id: str, clear_contract: bool) -> None:
    old_failures = orchestrator.state.setdefault("task_failed_model_routes", {}).pop(
        task_id, []
    )
    if old_failures:
        log_info(
            f"Cleared {len(old_failures)} cached route failures for {task_id} before retry."
        )
    if clear_contract:
        contract_failures = orchestrator.state.setdefault(
            "task_contract_failures", {}
        ).pop(task_id, {})
        if contract_failures:
            log_info(
                f"Cleared {len(contract_failures)} contract-failed routes for {task_id}."
            )


def clear_owner_retry_route_failures(orchestrator, resume_state: str) -> None:
    """An owner approval is an explicit retry: give the routes that failed before
    the pause a fresh attempt. QA retries clear only QA-scoped failures; legacy
    global entries stay for other roles."""
    qa_retry = resume_state == "TESTING" and orchestrator.state.get(
        "human_review_source"
    ) in {"QA", "QA_RESPONSE"}
    key = "qa_failed_model_routes" if qa_retry else "failed_model_routes"
    cleared = orchestrator.state.get(key, [])
    if cleared:
        log_info(f"Cleared {len(cleared)} cached route failures ({key}) before retry.")
    orchestrator.state[key] = []


def apply_approve(
    orchestrator: AgentOrchestrator, clear_route_failures: bool = False
) -> bool:
    """Resume a WAITING_FOR_OWNER pause at its recorded pass_state (falling
    back to resume_state), resetting the Developer budget after a Developer
    pause while retaining contract-failed routes unless explicitly cleared."""
    resume_state = owner_action_target(orchestrator.state, "approve")
    active_task_id = orchestrator.state.get("active_task_id")
    if active_task_id:
        source = orchestrator.state.get("human_review_source")
        if (
            source in {"Developer", "Orchestrator"}
            and not clear_route_failures
            and _all_available_developer_routes_failed_contract(
                orchestrator, active_task_id
            )
        ):
            log_error(
                "Every available Developer route for this task has failed its output contract. "
                "Use 'reject' to re-plan, or approve/continue with --clear-route-failures to retry them."
            )
            return False
        clear_task_route_failures(
            orchestrator, active_task_id, clear_contract=clear_route_failures
        )
        if source in {"Developer", "Orchestrator"}:
            for task in orchestrator.state.get("tasks", []):
                if task.get("id") == active_task_id:
                    task["revisions"] = 0
                    break
            orchestrator.state.setdefault("task_developer_calls", {})[
                active_task_id
            ] = 0
            orchestrator.state.setdefault("task_error_signatures", {}).pop(
                active_task_id, None
            )
    clear_owner_retry_route_failures(orchestrator, resume_state)
    orchestrator.clear_pause_request()
    if resume_state == "IMPLEMENTING":
        orchestrator.record_implementation_approval("approve")
    orchestrator.state["state"] = resume_state
    orchestrator.state.pop("human_review_source", None)
    orchestrator.state.pop("resume_state", None)
    orchestrator.state.pop("human_review_kind", None)
    orchestrator.save_state()
    log_success(f"Owner approval recorded; workflow resumed at {resume_state}.")
    return True


def _queue_human_review_revision(orchestrator, reset_revisions: bool) -> None:
    if reset_revisions:
        orchestrator.state["code_revisions"] = 0
    n = orchestrator.state.get("code_revisions", 0) + 1
    orchestrator.state["code_revisions"] = n
    orchestrator.state.setdefault("tasks", []).append(
        {
            "id": orchestrator.revision_task_id("HUMAN-REVIEW"),
            "description": f"Implement human review revisions:\n{orchestrator.state.get('human_review_details', '')}",
            "target_files": orchestrator.relevant_target_files(
                orchestrator.state.get("human_review_details", "")
            ),
            "status": "pending",
            **orchestrator.fix_task_levels(),
        }
    )


def _penalize_dissenting_qa(orchestrator) -> None:
    role_memory.record_event(orchestrator, "qa", "verdict_overridden")
    for qa_level in orchestrator.state.get("qa_dissenting_levels", []):
        qa_role = f"qa_{qa_level}"
        qa_backend = orchestrator.get_backend(qa_role)
        scoring.record_worker_event(
            orchestrator, "qa", qa_level, qa_backend, qa_role, -0.5
        )
        log_info(f"Recorded QA false-positive for qa_{qa_level} after owner override.")


def apply_review_decision(
    orchestrator: AgentOrchestrator,
    decision: str,
    reset_revisions: bool = False,
    snapshot_id: str = "",
    *,
    plan_feedback: str | None = None,
) -> None:
    """Apply a review or explicit content acceptance decision to an owner pause.
    `reset_revisions` (revise only, non-Architect/Manager source): clear
    code_revisions first so the auto-revise loop gets a fresh budget instead
    of immediately re-pausing if it was already at max_revisions."""
    next_state = owner_action_target(orchestrator.state, decision)
    if plan_feedback is not None:
        if decision != "revise":
            raise acceptance.AcceptanceError(
                "Plan feedback requires the revise decision."
            )
        acceptance.update_plan_feedback(orchestrator, plan_feedback)
    if decision == "preview-existing":
        preview = orchestrator.present_existing_changes()
        log_info(json.dumps(preview, ensure_ascii=False, indent=2))
        log_info(
            f"Confirm acceptance with: python3 orchestrator.py review accept-existing --snapshot {preview['id']} --run"
        )
        return
    if decision == "accept-existing":
        orchestrator.accept_existing_changes(snapshot_id)
    elif decision == "revise":
        orchestrator.state.pop("existing_changes_acceptance", None)
        if orchestrator.state.get("human_review_source") in {"Architect", "Manager"}:
            orchestrator.revoke_implementation_approval()
            feedback = orchestrator.state.get("pending_plan_feedback", "")
            latest = orchestrator.state.get("human_review_details", "")
            orchestrator.state["pending_plan_feedback"] = "\n\n".join(
                dict.fromkeys(item for item in (feedback, latest) if item)
            )
            orchestrator.state["plan_revisions"] = 0
            role_memory.record_event(orchestrator, "manager", "plan_revised_by_owner")
        else:
            _queue_human_review_revision(orchestrator, reset_revisions)
    if decision == "pass" and orchestrator.state.get("human_review_source") == "QA":
        _penalize_dissenting_qa(orchestrator)
    if decision in {"pass", "revise", "accept-existing"}:
        orchestrator.clear_pause_request()
    if decision == "pass" and next_state == "IMPLEMENTING":
        orchestrator.record_implementation_approval("pass")
    orchestrator.state["state"] = next_state
    for key in (
        "human_review_source",
        "human_review_kind",
        "resume_state",
        "pass_state",
        "human_review_details",
        "qa_dissenting_levels",
        "owner_acceptance_preview",
        "owner_acceptance_pending",
    ):
        orchestrator.state.pop(key, None)
    orchestrator.save_state()
    log_success(f"Human review '{decision}' recorded; workflow moved to {next_state}.")


def pick_continue_decision(orchestrator: AgentOrchestrator) -> tuple[str, bool]:
    """Use the same saved approval/retry decision as GUI and status reports."""
    return continue_decision(
        orchestrator.state, orchestrator.config.get("max_revisions", 2)
    )


def apply_continue(
    orchestrator: AgentOrchestrator, clear_route_failures: bool = False
) -> bool:
    """Apply the same safe continuation for CLI and GUI while holding the run lock."""
    current = orchestrator.state.get("state")
    if current == "WAITING_FOR_OWNER":
        owner_action_target(orchestrator.state, "continue")
        decision, reset_revisions = pick_continue_decision(orchestrator)
        if decision == "approve":
            return apply_approve(orchestrator, clear_route_failures)
        if clear_route_failures:
            task_id = orchestrator.state.get("active_task_id")
            if task_id:
                clear_task_route_failures(orchestrator, task_id, clear_contract=True)
        apply_review_decision(orchestrator, "revise", reset_revisions)
        return True
    if current in {"COMPLETED", "FAILED"}:
        raise RuntimeError("Workflow cannot be continued from its terminal state.")
    if (
        current == "WAITING_FOR_DELIVERY"
        and not orchestrator.manager.delivers_unconfirmed()
    ):
        raise RuntimeError(
            "Delivery confirmation is required; use deliver to show the Git impact."
        )
    if current not in STAGE_LABELS:
        raise RuntimeError(
            "Unknown workflow state; inspect the saved state before continuing."
        )
    orchestrator.clear_pause_request()
    return True


def run_workflow(orchestrator: AgentOrchestrator) -> None:
    orchestrator.run_to_end()


def _show_waiting_delivery_preview(
    orchestrator: AgentOrchestrator, preview: dict
) -> str:
    preview = orchestrator.present_delivery_preview(preview)
    orchestrator.state["presented_delivery_snapshot"] = dict(preview)
    orchestrator.save_state()
    snapshot_id = delivery_snapshot_id(preview)
    print(json.dumps(preview, ensure_ascii=False, indent=2))
    criteria = preview.get("acceptance", [])
    if not criteria:
        log_info("此任務未建立驗收條件")
    if any(row["kind"] == "manual" for row in criteria):
        log_info(
            "Record manual evidence with: python3 orchestrator.py deliver "
            f"--verify CRITERION passed --snapshot {snapshot_id} --reason 'Observed result and environment'"
        )
    if any(row["status"] == "failed" for row in criteria):
        log_info(
            "Request revisions with: python3 orchestrator.py deliver "
            f"--revise CRITERION --snapshot {snapshot_id} --reason 'Revision instructions'"
        )
        return snapshot_id
    pending_reason = (
        " --reason 'Why this pending evidence is acceptable'"
        if any(row["status"] == "pending" for row in criteria)
        else ""
    )
    log_info(
        "Review this Git impact, then confirm with: "
        f"python3 orchestrator.py deliver --confirm {snapshot_id}{pending_reason}"
    )
    return snapshot_id


def _deliver_waiting_workflow(
    orchestrator: AgentOrchestrator, confirm_id: str | None, acceptance_reason: str = ""
) -> int:
    from orchestrator.core.log import log_warning

    try:
        operation = orchestrator.delivery_operation()
        if orchestrator.manager.prepare_delivery():
            return 0

        preview = orchestrator.get_delivery_preview()
        displayed = orchestrator.state.get("delivery_preview_presented", False)
        current_id = delivery_snapshot_id(preview)
        if confirm_id is None:
            _show_waiting_delivery_preview(orchestrator, preview)
            return 0
        if not displayed or confirm_id != current_id:
            _show_waiting_delivery_preview(orchestrator, preview)
            log_warning(
                "The preview was not confirmed or has changed; review and confirm it again."
            )
            return 1

        try:
            orchestrator.confirm_delivery(
                preview,
                operation,
                **(
                    {"acceptance_reason": acceptance_reason}
                    if acceptance_reason
                    else {}
                ),
            )
        except (DeliveryRepairQueued, acceptance.AcceptanceError):
            raise
        except RuntimeError as error:
            fresh_preview = orchestrator.get_delivery_preview()
            _show_waiting_delivery_preview(orchestrator, fresh_preview)
            log_warning(
                f"Delivery confirmation failed: {error} Review the preview above and confirm again."
            )
            return 1

        orchestrator.step_waiting_for_delivery()
        if orchestrator.state.get("state") == "COMPLETED" and orchestrator.state.get(
            "delivery", {}
        ).get("delivered"):
            log_success("Delivery was confirmed and merged successfully.")
            return 0
        log_error(
            "Delivery did not complete; inspect the preserved worktree and repair report."
        )
        return 1
    except DeliveryRepairQueued as error:
        log_warning(str(error))
        orchestrator.run_to_end()
        return 1
    except (OSError, RuntimeError, ValueError) as error:
        log_error(f"Delivery could not proceed safely: {error}")
        return 1


def ollama_available(url: str) -> bool:
    return ollama_endpoint.available(url)


def configure_ollama(orchestrator: AgentOrchestrator):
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


def set_pause_request(
    orchestrator: AgentOrchestrator, cancel: bool = False, source: str = "cli"
) -> None:
    path = orchestrator.pause_request_path
    if cancel:
        if path.exists():
            path.unlink()
            log_success("Pending pause request cancelled.")
        else:
            log_info("No pending pause request to cancel.")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(
                {
                    "requested_at": datetime.now(timezone.utc).isoformat(),
                    "source": source,
                },
                handle,
            )
            handle.flush()
            os.fsync(handle.fileno())
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
    os.replace(temporary, path)
    log_success("Pause requested; the workflow will stop after its current step.")


_BRAIN_SUBCOMMANDS: dict[str, tuple[str, list[tuple[tuple, dict]]]] = {
    "search": ("Search company memory", [(("query",), {})]),
    "prune": (
        "Prune old memories",
        [
            (
                ("--keep",),
                {
                    "type": int,
                    "default": 200,
                    "help": "Number of most recent memories to keep (default: 200)",
                },
            )
        ],
    ),
    "report": (
        "Show role memory metrics and baseline progress",
        [
            (
                ("--runs",),
                {
                    "type": int,
                    "default": memory_report.DEFAULT_RUNS,
                    "help": "Number of most recent attempts to show (default: 20)",
                },
            )
        ],
    ),
    "list": (
        "List role memories (retired ones only with --all or --status)",
        [
            (("--role",), {"help": "Only this role family (e.g. qa, developer, all)"}),
            (("--kind",), {"choices": ("decision", "lesson", "expertise")}),
            (
                ("--status",),
                {"choices": ("pending_approval", "trial", "active", "retired")},
            ),
            (("--all",), {"action": "store_true", "help": "Include retired"}),
            (
                ("--enforceable",),
                {
                    "action": "store_true",
                    "help": "Only promoted lessons with a trigger key (upgrade candidates)",
                },
            ),
        ],
    ),
    "show": (
        "Show one role memory: source events, injections and retirement reason",
        [(("id",), {"type": int})],
    ),
    "remember": (
        "Save an owner decision (injected into every backend of that role family)",
        [
            (("text",), {}),
            (("--role",), {"help": "Role family (e.g. qa, developer, or all)"}),
            (("--kind",), {"choices": ("decision", "expertise"), "default": None}),
            (
                ("--replace",),
                {"type": int, "help": "Replace the text of this memory id"},
            ),
        ],
    ),
    "forget": (
        "Delete an owner decision or retire a learned memory",
        [(("id",), {"type": int})],
    ),
    "approve": (
        "Approve a learned QA/Reviewer/Architect memory so it starts its trial",
        [(("id",), {"type": int})],
    ),
    "restore": (
        "Put a retired learned memory back on trial with its counts reset",
        [(("id",), {"type": int})],
    ),
    "enforce": (
        "Start a request to add a test or lint rule for an active lesson",
        [(("id",), {"type": int})],
    ),
}
_LOCKED_BRAIN_SUBCOMMANDS = frozenset(
    {"prune", "remember", "forget", "approve", "restore", "enforce"}
)


def _add_brain_parsers(subparsers) -> None:
    brain_parser = subparsers.add_parser(
        "brain", help="Inspect or prune the internal company memory"
    )
    brain_sub = brain_parser.add_subparsers(dest="brain_command")
    for name, (help_text, arguments) in _BRAIN_SUBCOMMANDS.items():
        sub = brain_sub.add_parser(name, help=help_text)
        for flags, options in arguments:
            sub.add_argument(*flags, **options)


_LOCKED_STAFF_SUBCOMMANDS = frozenset({"promote", "revert"})


def _add_staffing_parsers(subparsers) -> None:
    subparsers.add_parser(
        "doctor",
        help="Check backend CLIs and configured Ollama models without calling a model",
    )
    subparsers.add_parser(
        "roster", help="Show today's available RD/QA roles (staff and vendors)"
    )
    subparsers.add_parser("vendors", help="Show the paid-vendor scorecard")
    staff_parser = subparsers.add_parser(
        "staff", help="Promote an ollama model to a developer level, or undo it"
    )
    staff_sub = staff_parser.add_subparsers(dest="staff_command")
    staff_sub.add_parser("report", help="List the recorded staff promotions")
    promote = staff_sub.add_parser(
        "promote", help="Route a developer level to a named ollama model"
    )
    promote.add_argument("role", choices=["developer_middle", "developer_senior"])
    promote.add_argument("--model", required=True, help="Installed ollama model")
    revert = staff_sub.add_parser("revert", help="Restore the config of a promotion")
    revert.add_argument("id", type=int)
    revert.add_argument(
        "--force",
        action="store_true",
        help="Revert even if the role's settings changed since the promotion",
    )


def _add_review_parser(subparsers) -> None:
    review_parser = subparsers.add_parser("review", help="Decide a paused human review")
    review_parser.add_argument(
        "decision",
        choices=[
            "pass",
            "revise",
            "reject",
            "preview-plan",
            "preview-existing",
            "accept-existing",
        ],
    )
    review_parser.add_argument(
        "--reason", help="Owner feedback for revising acceptance criteria in the plan"
    )
    review_parser.add_argument(
        "--snapshot", default="", help="Snapshot ID shown by review preview-existing"
    )
    review_parser.add_argument(
        "--run", action="store_true", help="Continue the workflow after the decision"
    )
    review_parser.add_argument(
        "--reset-revisions",
        action="store_true",
        help="With 'revise': clear the code/plan revision counter first, giving the "
        "auto-revise loop a fresh budget instead of immediately re-pausing if it "
        "was paused for hitting max_revisions. Keeps the current worktree and "
        "tasks -- unlike 'reset', nothing already implemented is discarded.",
    )
    review_parser.add_argument(
        "--remember",
        action="store_true",
        help="With revise --reason: also save the reason as a manager-family owner decision",
    )


def _add_task_parser(subparsers) -> None:
    task_parser = subparsers.add_parser(
        "task",
        help="Run one routed model call and print the reply (writes no state; "
        "files change only under --target)",
        description="Run one model call through the role's configured routes. The "
        "config is read from the project in the current directory; --workspace is "
        "the directory the cloud CLIs see, and files there change only for the "
        "--target files. Exit "
        "status: 0 success, 3 no model ran (the caller may use its own model), "
        "1 any other failure.",
    )
    task_parser.add_argument("--role", required=True, help="Role whose routes to use")
    task_parser.add_argument(
        "--prompt-file", required=True, help="UTF-8 file holding the prompt"
    )
    task_parser.add_argument(
        "--workspace", required=True, help="Directory the cloud CLIs run in"
    )
    task_parser.add_argument(
        "--target",
        action="append",
        default=None,
        help="Relative file the reply may write; repeatable. Without it the task is "
        "text only",
    )
    task_parser.add_argument(
        "--json", action="store_true", help="Print one JSON line instead of the reply"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Multi-Agent Orchestrator CLI")
    subparsers = parser.add_subparsers(dest="command", help="Sub-commands")

    subparsers.add_parser(
        "init", help="Initialize the .ai-company folder and configuration"
    )

    start_parser = subparsers.add_parser("start", help="Start a new multi-agent task")
    start_parser.add_argument(
        "prompt", type=str, help="The development task prompt or request"
    )
    start_parser.add_argument(
        "--image",
        action="append",
        default=[],
        help="Screenshot or mockup path for UI/UX visual review; repeat for multiple images",
    )
    start_parser.add_argument(
        "--research",
        action="store_true",
        help="Run Sales and RA research only; skip code delivery roles",
    )

    subparsers.add_parser("step", help="Run the next step in the state machine")
    subparsers.add_parser("run", help="Run the agent loop to completion")
    pause_parser = subparsers.add_parser(
        "pause",
        help="Pause after the current step; use --cancel to cancel a pending pause",
    )
    pause_parser.add_argument("--cancel", action="store_true")
    pause_parser.add_argument(
        "--cancel-model",
        action="store_true",
        help="Cancel the current CLI model call and pause",
    )
    pause_parser.add_argument(
        "--source", choices=("cli", "gui"), default="cli", help=argparse.SUPPRESS
    )
    deliver_parser = subparsers.add_parser(
        "deliver", help="Preview or confirm delivery of a completed workflow"
    )
    delivery_action = deliver_parser.add_mutually_exclusive_group()
    delivery_action.add_argument(
        "--confirm", help="Previously displayed delivery token"
    )
    delivery_action.add_argument(
        "--verify",
        nargs=2,
        metavar=("CRITERION", "STATUS"),
        help="Record a manual acceptance result (passed or failed)",
    )
    delivery_action.add_argument(
        "--revise",
        action="append",
        metavar="CRITERION",
        help="Request revisions for a criterion; repeat to select multiple criteria",
    )
    deliver_parser.add_argument(
        "--snapshot", help="Displayed snapshot ID for verification or revisions"
    )
    deliver_parser.add_argument(
        "--reason",
        help="Observed evidence, revision instructions, or reason to accept pending criteria",
    )
    gui_parser = subparsers.add_parser("gui", help="Open the local workflow dashboard")
    gui_parser.add_argument("--port", type=int, help="HTTP port (defaults to config)")
    continue_parser = subparsers.add_parser(
        "continue",
        help="Auto-resume from wherever the project is: picks approve or revise "
        "for a paused review (auto-clearing the revision counter if needed) and "
        "keeps running. Use when you don't want to think about which command "
        "applies to the current pause.",
    )
    continue_parser.add_argument(
        "--clear-route-failures",
        action="store_true",
        help="Clear cached temporary and contract route failures for the active task before continuing.",
    )
    subparsers.add_parser(
        "status", help="Get current orchestrator status and logs info"
    )
    approve_parser = subparsers.add_parser(
        "approve", help="Approve a workflow paused for owner review"
    )
    approve_parser.add_argument(
        "--run", action="store_true", help="Continue the workflow after approval"
    )
    approve_parser.add_argument(
        "--clear-route-failures",
        action="store_true",
        help="Clear cached temporary and contract route failures for the active task before approval.",
    )
    _add_review_parser(subparsers)

    reject_parser = subparsers.add_parser(
        "reject",
        help="Send the whole project back to PLANNING, keeping the original "
        "request prompt so it gets re-planned from the same ask. Unlike "
        "'reset', nothing has to be re-typed.",
    )
    reject_parser.add_argument(
        "--run", action="store_true", help="Continue the workflow after rejecting"
    )

    reset_parser = subparsers.add_parser(
        "reset",
        help="Full restart: clears the saved request prompt too, so 'start' "
        "must be run again before 'run'. Use 'reject' instead to keep the "
        "same prompt and just re-plan.",
    )
    reset_parser.add_argument(
        "--state",
        choices=sorted(STAGE_LABELS),
        default="PLANNING",
        help="Reset state to a known workflow state (default: PLANNING)",
    )

    backend_parser = subparsers.add_parser(
        "set-backend", help="Set the agent backend for a role"
    )
    backend_parser.add_argument(
        "role",
        choices=[
            "manager",
            "architect",
            "developer",
            "reviewer",
            "qa",
            "assistant",
            "ra",
            "security",
            "sales",
            "sre",
            "devops",
            "uiux",
            "uiux_visual_review",
            "fae",
            "integration",
        ],
        help="The agent role",
    )
    backend_parser.add_argument(
        "backend",
        choices=["ollama", "codex", "agy"],
        help="The backend to use",
    )

    ollama_url_parser = subparsers.add_parser(
        "set-ollama-url", help="Set the Ollama API URL"
    )
    ollama_url_parser.add_argument(
        "url", help="auto, or an explicit Ollama API base URL"
    )

    weights_parser = subparsers.add_parser(
        "weights", help="Show or adjust internal staff trust weights"
    )
    weights_sub = weights_parser.add_subparsers(dest="weights_command")
    weights_set_parser = weights_sub.add_parser(
        "set", help="Manually override a staff weight"
    )
    weights_set_parser.add_argument("role", choices=["rd", "qa"])
    weights_set_parser.add_argument("level", choices=["senior", "middle", "junior"])
    weights_set_parser.add_argument("value", type=float)

    for add_parsers in (_add_staffing_parsers, _add_brain_parsers, _add_task_parser):
        add_parsers(subparsers)

    return parser


def _cmd_init(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.init_project()
    except (RuntimeError, OSError) as error:
        log_error(str(error))
        return 1
    orchestrator.load_config_and_state()
    configure_ollama(orchestrator)


def new_run_state(*, image_paths=(), research=False, ollama_reachable=True) -> dict:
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
    orchestrator: AgentOrchestrator, image_args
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
    image_args=(),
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


def _cmd_start(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    started = start_request(
        orchestrator, args.prompt, image_args=args.image, research=args.research
    )
    return None if started else 1


def _cmd_step(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    orchestrator.step()


def _cmd_run(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    run_workflow(orchestrator)


def _cmd_pause(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    if args.cancel_model:
        if args.cancel:
            raise ValueError("--cancel and --cancel-model cannot be combined")
        orchestrator.request_pause(cancel_model=True)
    else:
        set_pause_request(orchestrator, args.cancel, args.source)


def _cmd_deliver(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
        if args.verify or args.revise:
            if orchestrator.state.get("state") != "WAITING_FOR_DELIVERY":
                raise acceptance.AcceptanceError(
                    "Workflow is not waiting for delivery."
                )
            if args.verify:
                acceptance.record_manual(
                    orchestrator,
                    args.snapshot or "",
                    *args.verify,
                    args.reason or "",
                )
                log_success(
                    "Manual result recorded. Run deliver to review a new snapshot."
                )
            else:
                acceptance.revise(
                    orchestrator,
                    args.snapshot or "",
                    args.revise,
                    args.reason or "",
                )
                log_success(
                    "Acceptance revisions queued. Run continue to start implementation."
                )
            return 0
        if args.snapshot is not None or (
            args.reason is not None and args.confirm is None
        ):
            raise acceptance.AcceptanceError(
                "Use --snapshot with --verify or --revise, and --reason with an acceptance action."
            )
        if orchestrator.state.get("state") == "WAITING_FOR_DELIVERY":
            return _deliver_waiting_workflow(
                orchestrator, args.confirm, args.reason or ""
            )
        if args.reason is not None:
            raise acceptance.AcceptanceError(
                "Acceptance confirmation requires a current delivery preview."
            )
        from orchestrator.core.delivery import deliver

        delivery = orchestrator.state.get("delivery", {})
        if args.confirm is None:
            if orchestrator.state.get("state") != "COMPLETED" or delivery.get(
                "delivered"
            ):
                log_error("No undelivered completed workflow is available.")
                return 1
            return 0 if deliver(orchestrator) is False and delivery.get("token") else 1
        return 0 if deliver(orchestrator, args.confirm) else 1
    except (
        FileNotFoundError,
        json.JSONDecodeError,
        acceptance.AcceptanceError,
    ) as error:
        log_error(f"Project is not ready for delivery: {error}")
        return 1


def _cmd_gui(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    port = args.port
    if port is None and orchestrator.config_path.exists():
        try:
            config = json.loads(orchestrator.config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            log_error(f"Cannot read GUI configuration: {error}")
            return 1
        port = config.get("gui_port", 8765)
    from orchestrator.gui import serve

    try:
        serve(orchestrator.workspace, 8765 if port is None else port)
    except ValueError as error:
        log_error(str(error))
        return 1


def _print_status_tasks(tasks: list) -> None:
    if not tasks:
        print(f"\n{'No tasks parsed yet.'}")
        return
    print(f"\n{'Action Items'} ({len(tasks)} total):")
    for t in tasks:
        status_color = (
            Colors.GREEN if t.get("status") == "completed" else Colors.WARNING
        )
        print(
            f" - [{status_color}{t.get('status')}{Colors.ENDC}] {t.get('id')}: {t.get('description', '')}"
        )


def _cmd_status(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        from orchestrator.core.runlock import RunLock

        snapshot = read_snapshot(orchestrator.status_path)
        if orchestrator._completed_run_needs_preservation(snapshot):
            snapshot = dict(snapshot)
            snapshot["state"] = "WAITING_FOR_DELIVERY"
        log_header("ORCHESTRATOR STATUS")
        print(
            f"{'Current State:':<20}{Colors.BOLD}{snapshot.get('state', 'unknown')}{Colors.ENDC}"
        )
        print(
            f"{'Plan Revisions:':<20}{snapshot.get('plan_revisions', 0)}/{snapshot.get('max_revisions', 0)}"
        )
        print(
            f"{'Code Revisions:':<20}{snapshot.get('code_revisions', 0)}/{snapshot.get('max_revisions', 0)}"
        )
        _print_status_tasks(snapshot.get("tasks", []))
        holder = RunLock.read_holder(orchestrator.ai_dir)
        print(
            f"\nRunning command: {holder.get('command')} (PID {holder.get('pid')})"
            if holder
            else "\nRunning command: none"
        )
        pause_pending = orchestrator.pause_request_path.exists()
        print(f"Pause request: {'pending' if pause_pending else 'none'}")
        router_off = router_status_line(snapshot)
        if router_off:
            print(router_off)
        print("Next actions:")
        for action in next_actions(
            snapshot, busy=bool(holder), pause_requested=pause_pending
        ):
            print(f" - {action['command']}: {action['description']}")
        if acceptance.awaiting_plan_review(snapshot) and acceptance.plan_rows(snapshot):
            print(" - review preview-plan: Show the proposed acceptance criteria")
        delivery_preview = snapshot.get("delivery", {}).get("preview")
        if delivery_preview:
            print(f"\n{delivery_preview}")
    except (FileNotFoundError, json.JSONDecodeError):
        log_error("No valid status snapshot. Run 'python3 orchestrator.py init' first.")
        return 1


def _cmd_approve(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
        if orchestrator.state.get("state") != "WAITING_FOR_OWNER":
            log_error(f"Cannot approve from state: {orchestrator.state.get('state')}")
            return 1
        if not apply_approve(orchestrator, args.clear_route_failures):
            return 1
        if args.run:
            run_workflow(orchestrator)
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1


def _cmd_review(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
        if orchestrator.state.get("state") != "WAITING_FOR_OWNER":
            log_error(f"Cannot review from state: {orchestrator.state.get('state')}")
            return 1
        if args.decision == "preview-plan":
            if args.reason is not None or not acceptance.awaiting_plan_review(
                orchestrator.state
            ):
                raise acceptance.AcceptanceError(
                    "The workflow is not waiting for acceptance criteria approval."
                )
            criteria = acceptance.plan_rows(orchestrator.state)
            if criteria:
                print(json.dumps(criteria, ensure_ascii=False, indent=2))
            else:
                log_info("This plan has no per-requirement acceptance criteria.")
            return 0
        if args.remember:
            overflow = memory_inject.decision_overflow(
                orchestrator, "manager", args.reason.strip()
            )
            if overflow:
                log_error(overflow)
                return 1
        apply_review_decision(
            orchestrator,
            args.decision,
            args.reset_revisions,
            args.snapshot,
            **({"plan_feedback": args.reason} if args.reason is not None else {}),
        )
        if args.remember and not memory_inject.write_owner_memory(
            orchestrator, "manager", "decision", args.reason.strip()
        ):
            log_error(
                "The review decision was applied, but the owner decision was not saved; "
                "run brain remember --role manager … again."
            )
            return 1
        if args.run and args.decision not in {"reject", "preview-existing"}:
            run_workflow(orchestrator)
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1


def _cmd_continue(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
        if not apply_continue(orchestrator, args.clear_route_failures):
            return 1
        run_workflow(orchestrator)
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1


def _cmd_reject(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
        clear_run_state(
            orchestrator, "PLANNING", discard_worktree=True, reason="reject"
        )
        orchestrator.save_state()
        log_success(
            "Project sent back to PLANNING; the original request prompt was kept."
        )
        if args.run:
            run_workflow(orchestrator)
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1


def _cmd_reset(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
        clear_run_state(orchestrator, args.state, discard_worktree=True, reason="reset")
        if orchestrator.request_path.exists():
            orchestrator.request_path.unlink()
        orchestrator.save_state()
        log_success(
            f"State reset to {args.state}; the request prompt was cleared -- "
            "run 'start' again before 'run'."
        )
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1


def _save_config_file(orchestrator: AgentOrchestrator, changes: dict) -> None:
    try:
        scoring.write_config_changes(orchestrator.config_path, changes)
    except OSError as error:
        raise RuntimeError(
            f"Cannot write {orchestrator.config_path}: {error}; the previous config was kept."
        ) from error


def _routes_for_backend(config: dict, role: str, backend: str) -> list[list[str]]:
    """Keep the role's existing routes on `backend` (owner model pins); else a default route."""
    kept = [
        list(route)
        for route in config.get("role_model_routes", {}).get(role, [])
        if route[0] == backend
    ]
    return kept or [[backend, DEFAULT_AGY_SELECTOR if backend == "agy" else "auto"]]


def _cmd_set_backend(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
        roles = (
            ["developer_senior", "developer_middle", "developer_junior"]
            if args.role == "developer"
            else ["qa_senior", "qa_middle", "qa_junior"]
            if args.role == "qa"
            else [args.role]
        )
        routes = {
            role: _routes_for_backend(orchestrator.config, role, args.backend)
            for role in roles
        }
        for role in roles:
            orchestrator.config["backends"][role] = args.backend
        orchestrator.config.setdefault("role_model_routes", {}).update(routes)
        _save_config_file(
            orchestrator,
            {
                "backends": dict.fromkeys(roles, args.backend),
                "role_model_routes": routes,
            },
        )
        log_success(
            f"Successfully configured '{args.role}' backend to '{args.backend}'"
        )
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1


def _cmd_set_ollama_url(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.init_project()
    except OSError as error:
        log_error(str(error))
        return 1
    orchestrator.load_config_and_state()
    orchestrator.config["ollama_url"] = args.url.rstrip("/")
    _save_config_file(orchestrator, {"ollama_url": orchestrator.config["ollama_url"]})
    log_success(f"Ollama API URL set to {orchestrator.config['ollama_url']}")


def _cmd_weights(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    if args.weights_command == "set":
        if not (scoring.WEIGHT_MIN <= args.value <= scoring.WEIGHT_MAX):
            log_error(
                f"Weight must be between {scoring.WEIGHT_MIN} and {scoring.WEIGHT_MAX}."
            )
            return 1
        orchestrator.config.setdefault("worker_weights", {}).setdefault(args.role, {})[
            args.level
        ] = args.value
        _save_config_file(
            orchestrator, {"worker_weights": {args.role: {args.level: args.value}}}
        )
        log_success(f"Set {args.role}/{args.level} trust weight to {args.value}")
    else:
        log_header("INTERNAL STAFF TRUST WEIGHTS")
        for role, levels in orchestrator.config.get("worker_weights", {}).items():
            for level, weight in levels.items():
                print(f" - {role}/{level}: {weight}")


def _cmd_roster(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    from orchestrator.core import roster

    data = roster.snapshot(orchestrator)
    log_header("TODAY'S ROSTER")
    for role, info in data["available_roles"].items():
        status_color = Colors.GREEN if info["status"] == "available" else Colors.FAIL
        score = info.get("weight", info.get("rating"))
        print(
            f" - {role} ({info['type']}, backend={info['backend']}): {status_color}{info['status']}{Colors.ENDC} score={score}"
        )
    if data["unavailable_backends"]:
        print(f"\nUnavailable backends: {', '.join(data['unavailable_backends'])}")


def _cmd_vendors(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    log_header("VENDOR SCORECARD")
    vendor_scores = orchestrator.config.get("vendor_scores", {})
    if not vendor_scores:
        print("No vendor activity recorded yet.")
    for key, info in vendor_scores.items():
        print(
            f" - {key}: rating={info.get('rating')} jobs={info.get('jobs')} failures={info.get('failures')}"
        )


def _cmd_brain(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    # Before the load below, which can rewrite state.json: a refusal changes nothing.
    if args.brain_command == "enforce":
        return brain_cli.enforce(orchestrator, args)
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    handler = brain_cli.HANDLERS.get(args.brain_command)
    if handler is None:
        log_error(
            "Specify a brain subcommand: search, prune, report, list, show, remember, forget, approve, restore or enforce."
        )
        return 1
    return handler(orchestrator, args)


def _cmd_doctor(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    if not orchestrator.config_path.exists():
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    try:
        config = doctor.load_config(orchestrator.config_path)
    except (OSError, json.JSONDecodeError, ValueError) as error:
        log_error(f"Cannot read config.json: {error}")
        return 1
    findings = doctor.check(
        config,
        orchestrator.config_path.relative_to(orchestrator.workspace),
        workspace=orchestrator.workspace if orchestrator.has_git else None,
    )
    if not findings:
        log_success("No problems found.")
        return 0
    log_header("DOCTOR FINDINGS")
    for finding in findings:
        print(f" - {finding}")
    return 1


def _cmd_staff(orchestrator: AgentOrchestrator, args: argparse.Namespace):
    try:
        orchestrator.load_config_and_state()
    except FileNotFoundError:
        log_error(
            "Project not initialized. Please run 'python3 orchestrator.py init' first."
        )
        return 1
    handler = staff_cli.HANDLERS.get(args.staff_command)
    if handler is None:
        log_error("Specify a staff subcommand: report, promote or revert.")
        return 1
    return handler(orchestrator, args)


COMMAND_HANDLERS = {
    "init": _cmd_init,
    "start": _cmd_start,
    "step": _cmd_step,
    "run": _cmd_run,
    "pause": _cmd_pause,
    "deliver": _cmd_deliver,
    "gui": _cmd_gui,
    "status": _cmd_status,
    "approve": _cmd_approve,
    "review": _cmd_review,
    "continue": _cmd_continue,
    "reject": _cmd_reject,
    "reset": _cmd_reset,
    "set-backend": _cmd_set_backend,
    "set-ollama-url": _cmd_set_ollama_url,
    "weights": _cmd_weights,
    "roster": _cmd_roster,
    "vendors": _cmd_vendors,
    "brain": _cmd_brain,
    "staff": _cmd_staff,
    "doctor": _cmd_doctor,
    "task": task_cli.run_task,
}


def _run_cli(orchestrator: AgentOrchestrator | None = None):
    parser = _build_parser()
    args = parser.parse_args()
    if getattr(args, "remember", False) and args.reason is None:
        parser.error("--remember requires --reason")

    workspace = Path(os.getcwd())
    orchestrator = orchestrator or AgentOrchestrator(workspace)

    handler = COMMAND_HANDLERS.get(args.command)
    if handler is None:
        parser.print_help()
        return None
    return handler(orchestrator, args)


_LOCKED_COMMANDS = {
    "init",
    "start",
    "step",
    "run",
    "continue",
    "approve",
    "review",
    "reject",
    "reset",
    "deliver",
    "set-backend",
    "set-ollama-url",
}


def main():
    from orchestrator.core.runlock import RunLockBusy

    command = sys.argv[1] if len(sys.argv) > 1 else None
    locked = (
        command in _LOCKED_COMMANDS
        or (command == "weights" and len(sys.argv) > 2 and sys.argv[2] == "set")
        or (
            command == "brain"
            and len(sys.argv) > 2
            and sys.argv[2] in _LOCKED_BRAIN_SUBCOMMANDS
        )
        or (
            command == "staff"
            and len(sys.argv) > 2
            and sys.argv[2] in _LOCKED_STAFF_SUBCOMMANDS
        )
    )
    if not locked:
        return _run_cli()

    orchestrator = AgentOrchestrator(Path(os.getcwd()))
    try:
        with orchestrator.execution_lock():
            return _run_cli(orchestrator)
    except RuntimeError as error:
        if isinstance(error.__cause__, RunLockBusy):
            holder = error.__cause__.holder_info
            pid = holder.get("pid", "?")
            started = holder.get("started_at", "unknown time")
            active_command = holder.get("command", "unknown command")
            log_error(
                f"Another command is running: {active_command} (PID {pid}, started {started})."
            )
        else:
            log_error(str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main() or 0)
