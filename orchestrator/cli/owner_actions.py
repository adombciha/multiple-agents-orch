"""Owner workflow decisions: approve, review, continue, deliver, and pause."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

from orchestrator.backends import model_calls
from orchestrator.core.errors import DeliveryRepairQueued
from orchestrator.core.log import log_error, log_info, log_success
from orchestrator.core.state import AgentOrchestrator
from orchestrator.core.status import (
    STAGE_LABELS,
    continue_decision,
    owner_action_target,
)
from orchestrator.delivery import acceptance
from orchestrator.delivery.delivery_preview import delivery_snapshot_id
from orchestrator.memory import role_memory
from orchestrator.staff import scoring


def _usable_developer_routes(
    orchestrator: AgentOrchestrator, role: str
) -> list[list[str]]:
    """Every route a Developer call could select, in no particular order, without
    asking the router."""
    from orchestrator.backends import ollama_client, vendor_quota

    try:
        limit = max(0, int(orchestrator.config.get("max_ollama_routes_per_call", 2)))
    except (TypeError, ValueError):
        limit = 2
    routes = []
    ollama_added = False
    for backend, model in model_calls.configured_role_routes(orchestrator, role):
        if not vendor_quota.backend_available(orchestrator, backend):
            continue
        if backend != "ollama":
            routes.append([backend, model])
        elif not ollama_added:
            ollama_added = True
            if limit > 0:
                candidates = ollama_client.ollama_auto_candidates(
                    orchestrator, role, force_refresh=True
                )
                routes.extend(["ollama", item] for item in candidates)
    return routes


def _all_available_developer_routes_failed_contract(
    orchestrator: AgentOrchestrator, task_id: str
) -> bool:
    failed = orchestrator.state.get("task_contract_failures", {}).get(task_id, {})
    if not failed:
        return False
    task: dict[str, Any] = next(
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
    # Option A (#84): untried Ollama candidates are prioritized ahead of contract-failed
    # models on the next call, so any usable route not yet contract-failed allows retry.
    routes = _usable_developer_routes(orchestrator, role)
    available = [f"{backend}/{model}" for backend, model in routes]
    return bool(available) and all(route in failed for route in available)


def clear_task_route_failures(
    orchestrator: AgentOrchestrator, task_id: str, clear_contract: bool
) -> None:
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


def clear_owner_retry_route_failures(
    orchestrator: AgentOrchestrator, resume_state: str
) -> None:
    """An owner approval is an explicit retry: give the routes that failed before
    the pause a fresh attempt. QA retries clear only QA-scoped failures; legacy
    global entries stay for other roles."""
    qa_retry = resume_state == "TESTING" and orchestrator.state.get(
        "human_review_source"
    ) in {"QA", "QA_RESPONSE"}
    key: Literal["qa_failed_model_routes", "failed_model_routes"] = (
        "qa_failed_model_routes" if qa_retry else "failed_model_routes"
    )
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


def _queue_human_review_revision(
    orchestrator: AgentOrchestrator, reset_revisions: bool
) -> None:
    details = orchestrator.state.get("human_review_details", "")
    orchestrator.request_revision(
        source="Owner",
        feedback=details,
        description=f"Implement human review revisions:\n{details}",
        prefix="HUMAN-REVIEW",
        target_files=orchestrator.relevant_target_files(details),
        resume_state="IMPLEMENTING",
        pass_state="IMPLEMENTING",
        escalate_backend=False,
        penalty_levels=(),
        check_budget=False,
        reset_counter=reset_revisions,
        save=False,
    )


def _penalize_dissenting_qa(orchestrator: AgentOrchestrator) -> None:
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
        cast(dict[str, Any], orchestrator.state).pop(key, None)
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
    orchestrator: AgentOrchestrator, preview: dict[str, Any]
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
