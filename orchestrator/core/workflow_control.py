"""Pause control, execution locking, revision/replan transitions, specialists, and run loop."""

from __future__ import annotations

import os
import tempfile
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from orchestrator.core import log
from orchestrator.core.errors import DeliveryRepairQueued, ModelCallCancelled

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

SPECIALIST_ROLES = frozenset(
    "sales security ra sre devops uiux uiux_visual_review fae integration".split()
)

README_ONLY_MARKERS = (
    "only modify",
    "only allowed",
    "must not modify",
    "僅允許",
    "不得修改",
)


def _is_readme_only_scope(scope: str) -> bool:
    return "readme" in scope and any(m in scope for m in README_ONLY_MARKERS)


def _specialist_failed(failures: list[str] | None, role: str, error: Exception) -> None:
    log.log_warning(f"Optional {role} specialist failed: {error}")
    if failures is not None:
        failures.append(f"{role}: {log.describe_error(error)}")


def request_pause(self: AgentOrchestrator, *, cancel_model: bool = False) -> None:
    """Atomically persist a safe pause request independently of workflow state."""
    self.ai_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=self.ai_dir, delete=False
    ) as f:
        temp_path = Path(f.name)
        f.write("cancel-model\n" if cancel_model else "pause\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        os.replace(temp_path, self.pause_request_path)
    finally:
        temp_path.unlink(missing_ok=True)


def check_model_cancellation(self: AgentOrchestrator) -> None:
    try:
        cancelled = (
            self.pause_request_path.read_text(encoding="utf-8").strip()
            == "cancel-model"
        )
    except FileNotFoundError:
        cancelled = False
    if cancelled:
        raise ModelCallCancelled("Owner cancelled the current model call.")


def pause_requested(self: AgentOrchestrator) -> bool:
    return self.pause_request_path.exists()


def clear_pause_request(self: AgentOrchestrator) -> None:
    """Remove a pending pause request safely when resuming workflow execution."""
    with self.execution_lock():
        self.pause_request_path.unlink(missing_ok=True)


def check_pause_at_step_boundary(self: AgentOrchestrator) -> bool:
    """Persist a pause state at a workflow step boundary."""
    if not self.pause_requested():
        return False
    persisted_state = (
        self.read_state_snapshot() if self.state_path.exists() else self.state
    )
    current_state = persisted_state.get("state", "PLANNING")
    self.state["state"] = current_state
    self.pause_for_human_review(
        "Owner", "Pause requested by owner.", current_state, current_state
    )
    log.log_warning("Safe pause requested; workflow stopped at a step boundary.")
    return True


@contextmanager
def execution_lock(self: AgentOrchestrator) -> Iterator[None]:
    """Serialize workflow execution across processes and reentrant calls."""
    from orchestrator.core.runlock import RunLock, RunLockBusy

    owner = (os.getpid(), threading.get_ident())
    if self._execution_lock_owner == owner:
        self._execution_lock_depth += 1
        try:
            yield
        finally:
            self._execution_lock_depth -= 1
        return

    lock = RunLock(
        self.ai_dir, "workflow step", lock_name=self.execution_lock_path.name
    )
    try:
        lock.acquire()
    except RunLockBusy as error:
        raise RuntimeError("Workflow execution is already in progress.") from error

    self._execution_lock_owner = owner
    self._execution_lock_depth = 1
    try:
        yield
    finally:
        self._execution_lock_depth = 0
        self._execution_lock_owner = None
        lock.release()


def relevant_target_files(
    self: AgentOrchestrator, text: str, primary: str = ""
) -> list[str]:
    """Narrow a QA/Reviewer failure report down to the files it actually
    names, out of every file any task has ever targeted. Without this,
    a FIX task's target_files (the union of every task's target_files
    ever) keeps every file permanently in scope -- e.g. README.md stays
    a target forever just because some earlier task touched it once
    -- and per-file splitting then hands out a dead-end subtask for it
    on every single failure, with nothing relevant to actually fix.
    Falls back to the full set when nothing matches, so a failure that
    doesn't literally name its files by path still gets full scope.

    `primary` is a narrower slice of the same failure -- raw test output,
    where a path only shows up in the traceback of a file that actually
    broke. It wins whenever it names anything, because a thorough QA
    report also lists every file it merely *checked*, passing ones
    included, in its summary tables. Matching the whole report therefore
    fans a single real bug out into one dead-end subtask per project
    file, and testing cannot re-run until every one of them grinds
    through its own retry and escalation budget."""
    known_files = list(
        dict.fromkeys(
            path
            for task in self.state.get("tasks", [])
            for path in task.get("target_files", [])
        )
    )
    for source in (primary, text):
        matched = [path for path in known_files if path and path in source]
        if matched:
            return matched
    return known_files


def _resolve_pause_kind(source: str, decision_kind: str | None) -> str:
    from orchestrator.core.status import OwnerPauseKind

    raw = decision_kind or (
        OwnerPauseKind.REVIEW
        if source in {"Architect", "Manager", "Reviewer", "QA"}
        else OwnerPauseKind.RESUME
    )
    return raw.value if isinstance(raw, OwnerPauseKind) else str(raw)


def pause_for_human_review(
    self: AgentOrchestrator,
    source: str,
    details: str,
    resume_state: str,
    pass_state: str,
    *,
    decision_kind: str | None = None,
) -> None:
    from orchestrator.backends.telemetry import summary_markdown
    from orchestrator.core.status import (
        OwnerPauseKind,
        next_actions,
        owner_review_kind,
        workflow_decision,
    )

    requirements = (
        self.request_path.read_text(encoding="utf-8")
        if self.request_path.exists()
        else ""
    )
    chinese = any("\u4e00" <= char <= "\u9fff" for char in requirements)
    title = "人工審核報告" if chinese else "Human Review Report"
    review_kind = self._resolve_pause_kind(source, decision_kind)
    action_state = {
        **self.state,
        "state": "WAITING_FOR_OWNER",
        "human_review_source": source,
        "human_review_details": details,
        "resume_state": resume_state,
        "pass_state": pass_state,
        "human_review_kind": review_kind,
    }
    if owner_review_kind(action_state) == OwnerPauseKind.INVALID:
        raise RuntimeError("Owner decision kind does not match its saved transition.")
    decision = workflow_decision(action_state)
    conclusion = decision["title"] + "\n\n" + decision["explanation"]
    actions = next_actions(action_state)
    next_action = actions[0]["command"] if actions else "status"
    usage = summary_markdown(self)
    next_step = "後續動作" if chinese else "Next action"
    report = f"# {title}\n\n## 結論\n\n{conclusion}\n\n## 詳細資訊\n\n{details}\n\n## 後續動作\n\n{next_step}: `{next_action}`\n\n```bash\npython3 orchestrator.py {next_action}\n```\n"
    test_command_suggestion = self.state.get("test_command_suggestion")
    if test_command_suggestion:
        heading = (
            "QA 建議調整 test_command"
            if chinese
            else "QA suggests updating test_command"
        )
        report += f"\n\n## {heading}\n\n{test_command_suggestion}\n"
    if usage:
        report += f"\n\n{usage}\n"
    self.human_report_path.write_text(report, encoding="utf-8")
    self.state.update(
        {
            "state": "WAITING_FOR_OWNER",
            "human_review_source": source,
            "resume_state": resume_state,
            "pass_state": pass_state,
            "human_review_details": details,
            "human_review_kind": review_kind,
        }
    )
    self.save_state()


def consume_pause_request(self: AgentOrchestrator) -> bool:
    return self.check_pause_at_step_boundary()


def build_fix_task(
    self: AgentOrchestrator,
    prefix: str,
    description: str,
    target_files: list[str],
    *,
    start_index: int | None = None,
    contract_format: str = "file_blocks",
    task_id: str | None = None,
) -> dict[str, Any]:
    """Single canonical FIX task builder for QA, Reviewer, Owner and repair flows (#85)."""
    resolved_id = task_id or (
        self.revision_task_id(prefix, start_index)
        if start_index is not None
        else self.revision_task_id(prefix)
    )
    marker = "[FILE_EDIT_START:" if contract_format == "file_edits" else "[FILE_START:"
    return {
        "id": resolved_id,
        "description": description,
        "target_files": list(target_files),
        "output_contract": {
            "format": contract_format,
            "response_must_start_with": marker,
            "allow_prose": False,
        },
        "status": "pending",
        **self.fix_task_levels(),
    }


def _penalize_developers(
    self: AgentOrchestrator, penalty_levels: Iterable[str]
) -> None:
    from orchestrator.staff import scoring

    for rd_level in penalty_levels:
        rd_role = f"developer_{rd_level}"
        rd_backend = self.delivered_backend(rd_role, self.get_backend(rd_role))
        scoring.record_worker_event(self, "rd", rd_level, rd_backend, rd_role, -0.5)


def _pause_for_revision_budget(
    self: AgentOrchestrator,
    source: str,
    feedback: str,
    resume_state: str,
    pass_state: str,
    log_label: str,
    pause_only_at_budget: bool,
) -> None:
    from orchestrator.core.status import OwnerPauseKind

    if pause_only_at_budget:
        log.log_warning(f"Reached max {log_label} revisions. Pausing for human review.")
        self.pause_for_human_review(
            source,
            feedback,
            resume_state,
            pass_state,
            decision_kind=OwnerPauseKind.REVISE,
        )
    else:
        self.escalate_to_replan_or_pause(source, feedback, resume_state, pass_state)


def _record_revision_step(
    self: AgentOrchestrator,
    key: Literal["code_revisions", "plan_revisions"],
    state: str,
    prefix: str,
    desc: str,
    files: list[str] | None,
    save: bool,
    log_msg: str | None = None,
) -> dict[str, Any] | None:
    self.state[key] = self.state.get(key, 0) + 1
    self.state["state"] = state
    task = self.build_fix_task(prefix, desc, list(files or [])) if prefix else None
    if task is not None:
        self.state.setdefault("tasks", []).append(task)
    if save:
        self.save_state()
    if log_msg is not None:
        log.log_info(log_msg.format(count=self.state[key]))
    return task


def request_revision(
    self: AgentOrchestrator,
    *,
    source: str,
    feedback: str,
    description: str = "",
    prefix: str = "",
    target_files: list[str] | None = None,
    resume_state: str = "IMPLEMENTING",
    pass_state: str = "IMPLEMENTING",
    counter_key: Literal["code_revisions", "plan_revisions"] = "code_revisions",
    escalate_backend: bool = False,
    penalty_levels: Iterable[str] = (),
    check_budget: bool = True,
    reset_counter: bool = False,
    pause_only_at_budget: bool = False,
    log_label: str = "implementation",
    save: bool = True,
) -> dict[str, Any] | None:
    """Single revision/retry transition: optional escalation/penalty, budget check, FIX task (#85)."""
    if escalate_backend:
        self.escalate_developer_backend()
    self._penalize_developers(penalty_levels)
    if reset_counter:
        self.state[counter_key] = 0
    max_rev = self.config.get("max_revisions", 2)
    if check_budget and self.state.get(counter_key, 0) >= max_rev:
        args = (source, feedback, resume_state, pass_state)
        _pause_for_revision_budget(self, *args, log_label, pause_only_at_budget)
        return None
    msg = (
        f"Revising {log_label} (Revision {{count}}/{max_rev})..."
        if check_budget
        else None
    )
    desc = description or feedback
    return _record_revision_step(
        self, counter_key, resume_state, prefix, desc, target_files, save, msg
    )


def _append_escalation_note(
    self: AgentOrchestrator, source: str, feedback: str
) -> None:
    if not self.requirements_path.exists():
        return
    with open(self.requirements_path, "a", encoding="utf-8") as f:
        f.write(
            f"\n\n## Repeated failure during implementation (escalated by {source})\n\n"
            "A previous implementation attempt exhausted its revision budget "
            f"still failing {source} review. Reconsider the task/file "
            "breakdown -- files that must change together for a single "
            "fix (e.g. an HTML file and the scripts it loads) should be "
            "one task, not split across several. Failure feedback:\n\n"
            f"{feedback}\n"
        )


def escalate_to_replan_or_pause(
    self: AgentOrchestrator,
    source: str,
    feedback: str,
    resume_state: str,
    pass_state: str,
) -> bool:
    """Called where a review/QA stage would otherwise pause for a human
    after exhausting max_revisions on narrow, single-stage fix tasks.

    Repeated rejection on the same stage is often a sign the *task
    breakdown* is wrong, not that the developer needs another attempt --
    e.g. a bug spanning multiple files gets split into single-file FIX
    tasks that structurally can't touch all the files a real fix needs.
    Before giving up on automation entirely, give the Manager one
    bounded chance (`max_plan_escalations`, default 1) to reconsider the
    plan with the failure history in hand. Returns True if it escalated
    to DEVELOPING_PLAN, False if it paused for a human instead (already
    used its escalation, or none configured)."""
    max_escalations = self.config.get("max_plan_escalations", 1)
    if self.state.get("plan_escalations", 0) >= max_escalations:
        log.log_warning(
            f"Reached max plan escalations; pausing for human review after {source} rejection."
        )
        decision = (
            "revise"
            if source in {"Architect", "Manager", "Reviewer", "QA"}
            else "resume"
        )
        self.pause_for_human_review(
            source, feedback, resume_state, pass_state, decision_kind=decision
        )
        return False
    self.state["plan_escalations"] = self.state.get("plan_escalations", 0) + 1
    self.state["code_revisions"] = self.state["plan_revisions"] = 0
    self.state["state"] = "DEVELOPING_PLAN"
    _append_escalation_note(self, source, feedback)
    self.save_state()
    log.log_warning(
        f"Reached max code revisions after {source} rejection; escalating to the Manager for a plan reconsideration ({self.state['plan_escalations']}/{max_escalations})."
    )
    return True


def staffing(self: AgentOrchestrator, role: str) -> dict[str, int]:
    limits = self.config.get("staffing_limits", {}).get(role, {})
    selected = self.state.get("staffing", {}).get(role, {})

    def bounded(level: str) -> int:
        try:
            return max(0, min(int(selected.get(level, 0)), int(limits.get(level, 0))))
        except (TypeError, ValueError):
            return 0

    return {level: bounded(level) for level in ("senior", "middle", "junior")}


def allocate_workers(
    self: AgentOrchestrator, role: str, tasks: list[dict[str, Any]]
) -> tuple[list[tuple[str, str]], dict[str, str]]:
    levels = ("senior", "middle", "junior")
    level_key = f"{role}_level"
    required = {
        task.get(level_key, task.get("assignee_level", "senior")) for task in tasks
    }
    for level in required:
        if level not in levels or not self.staffing(role)[level]:
            raise ValueError(f"Manager staffing has no {role} {level} capacity")

    workers = [
        (f"{role}-{level}-{number}", level)
        for level in levels
        for number in range(1, self.staffing(role)[level] + 1)
    ]
    by_level = {
        level: [worker for worker in workers if worker[1] == level] for level in levels
    }
    next_worker = {level: 0 for level in levels}
    assignments = {}
    for task in tasks:
        level = task.get(level_key, task.get("assignee_level", "senior"))
        available = by_level.get(level)
        if not available:
            raise ValueError(f"No {role} {level} worker capacity is available")
        assignments[task["id"]] = available[next_worker.get(level, 0) % len(available)][
            0
        ]
        next_worker[level] = next_worker.get(level, 0) + 1

    self.state.setdefault("worker_assignments", {})[role] = assignments
    return workers, assignments


def fix_task_levels(self: AgentOrchestrator) -> dict[str, str]:
    base_role = self.state.get("last_developer_role", "developer_senior")
    role = self.state.get("developer_promotions", {}).get(base_role, base_role)
    level = role.rsplit("_", 1)[-1]
    limits = self.config.get("staffing_limits", {}).get("rd", {})
    if int(limits.get(level, 0)):
        staffing = self.state.setdefault("staffing", {}).setdefault("rd", {})
        staffing[level] = max(1, int(staffing.get(level, 0)))
    else:
        level = base_role.rsplit("_", 1)[-1]
    qa_level = self.state.get("last_qa_level", level)
    return {
        "rd_level": level,
        "qa_level": (qa_level if qa_level in {"junior", "middle", "senior"} else level),
    }


def _run_specialist(
    self: AgentOrchestrator,
    specialist: dict[str, Any],
    requirements: str,
    plan: str,
    context: str,
    visual_context: str,
    failures: list[str] | None,
) -> str | None:
    from orchestrator.backends import context_budget

    role = str(specialist.get("role", ""))
    specialist_agent = getattr(self, role, None)
    try:
        if specialist_agent:
            focus = specialist.get("reason", "")
            raw_context = "\n".join(
                part
                for part in (
                    context,
                    visual_context,
                    f"Research focus: {focus}" if focus else "",
                )
                if part
            )
            sys_prompt = str(getattr(specialist_agent, "system_prompt", ""))
            req_in, plan_in, ctx_in = context_budget.compact_specialist_inputs(
                self, role, requirements, plan, raw_context, system_prompt=sys_prompt
            )
            report = specialist_agent.review(req_in, plan_in, ctx_in)
            return f"## {role.title()}{f' — {focus}' if focus else ''}\n{report}"
        sys_prompt = f"You are the project's {role.title()} specialist."
        req_in, plan_in, ctx_in = context_budget.compact_specialist_inputs(
            self, role, requirements, plan, context, system_prompt=sys_prompt
        )
        prompt = f"Review this project only for your specialty.\n\nRequirements:\n{req_in}\n\nPlan:\n{plan_in}\n\nAdditional Context:\n{ctx_in or 'None'}\n\nReturn concise risks, missing requirements, and concrete acceptance criteria."
        report = self.call_agent(role, prompt, sys_prompt)
        return f"## {role.title()}\n{report}"
    except Exception as e:  # noqa: BLE001 - optional specialist; logged, review continues
        _specialist_failed(failures, role, e)
        return None


def consult_specialists(
    self: AgentOrchestrator,
    requirements: str,
    plan: str,
    context: str = "",
    roles: set[str] | None = None,
    *,
    failures: list[str] | None = None,
) -> str:
    request = (
        self.request_path.read_text(encoding="utf-8")
        if self.request_path.exists()
        else ""
    )
    scope = f"{request}\n{requirements}\n{plan}".lower()
    if self.state.get("workflow_mode") != "research" and _is_readme_only_scope(scope):
        log.log_info("README-only task; skipping specialist consultation.")
        return ""
    reports = []
    visual_context = "\n".join(
        f"[IMAGE: {path}]" for path in self.state.get("visual_image_paths", [])
    )
    for specialist in self.state.get("specialists", []):
        role = specialist.get("role")
        if role not in SPECIALIST_ROLES or roles is not None and role not in roles:
            continue
        section = _run_specialist(
            self, specialist, requirements, plan, context, visual_context, failures
        )
        if section is not None:
            reports.append(section)
    notes = "\n\n".join(reports)
    if notes:
        self.specialist_review_path.write_text(notes, encoding="utf-8")
    return notes


def ensure_visual_review_specialist(self: AgentOrchestrator) -> None:
    if self.state.get("visual_image_paths") and not any(
        item.get("role") == "uiux_visual_review"
        for item in self.state.get("specialists", [])
    ):
        self.state.setdefault("specialists", []).append(
            {"role": "uiux_visual_review", "reason": "Visual inputs provided"}
        )


def step_researching(self: AgentOrchestrator) -> None:
    log.log_header("RESEARCHING (Sales / RA)")
    requirements = self.requirements_path.read_text(encoding="utf-8")
    request = self.request_path.read_text(encoding="utf-8")
    failures: list[str] = []
    reports = self.consult_specialists(
        requirements, "Research-only workflow", failures=failures
    )
    if failures or not reports.strip():
        raise RuntimeError(
            "Research tracks did not all produce a report; "
            "no research report was written: "
            + ("; ".join(failures) or "no Sales/RA track returned a report")
        )
    prompt = f"""Write a human-readable research report in the same language as the request.\n\nRequest:\n{request}\n\nResearch reports:\n{reports}\n\nUse sections: Outcome, Findings, Risks and Caveats, Recommended Next Steps. State that legal conclusions require human legal review."""
    report = self.assistant.call_agent(
        "assistant",
        prompt,
        "You synthesize factual Sales and RA research for a human decision maker.",
    )
    self.human_report_path.write_text(report, encoding="utf-8")
    self.meeting_memory_path.write_text(report, encoding="utf-8")
    self.state["state"] = "COMPLETED"
    self.save_state()
    log.log_success(f"Research report saved to {self.human_report_path}")


def _require_known_state(self: AgentOrchestrator) -> None:
    from orchestrator.core.status import STAGE_LABELS

    current = self.state.get("state")
    if current not in STAGE_LABELS:
        raise RuntimeError(
            f"Unknown workflow state {current!r}; inspect {self.state_path} "
            "or use reset to start over."
        )


def _step_unlocked(self: AgentOrchestrator) -> bool:
    self.load_config_and_state()
    if self.check_pause_at_step_boundary():
        return False
    current_state = self.state["state"]
    log.log_info(f"Current state is: {current_state}")

    if current_state == "PLANNING":
        self.step_planning()
    elif current_state == "DEVELOPING_PLAN":
        self.step_developing_plan()
    elif current_state == "REVIEWING_PLAN":
        self.step_reviewing_plan()
    elif current_state == "IMPLEMENTING":
        self.step_implementing()
    elif current_state == "TESTING":
        self.step_testing()
    elif current_state == "REVIEWING_CODE":
        self.step_reviewing_code()
    elif current_state == "WAITING_FOR_DELIVERY":
        self.step_waiting_for_delivery()
    elif current_state == "COMPLETED":
        self.step_completed()
    elif current_state == "RESEARCHING":
        self.step_researching()
    elif current_state == "WAITING_FOR_OWNER":
        from orchestrator.core.status import next_actions

        actions = next_actions(self.state)
        choices = ", ".join(action["command"] for action in actions)
        log.log_warning(f"Currently waiting for owner review. Next actions: {choices}")
    elif current_state == "FAILED":
        log.log_error("Workflow failed. Please reset or start a new task.")
    else:
        self._require_known_state()
    return True


def step(self: AgentOrchestrator) -> bool:
    with self.execution_lock():
        try:
            return self._step_unlocked()
        except ModelCallCancelled:
            self.check_pause_at_step_boundary()
            return False


def _reload_after_step(self: AgentOrchestrator) -> bool:
    """Reload after a finished step; never let a reload failure escape the run loop."""
    try:
        self.load_config_and_state()
        return True
    except Exception as error:  # noqa: BLE001 - surfaced as a human-review pause or logged
        current = self.state.get("state", "PLANNING")
        if current in {"COMPLETED", "WAITING_FOR_OWNER", "FAILED"}:
            # The step already stopped the run; keep its own record.
            log.log_error(
                f"Could not reload workflow state: {log.describe_error(error)}"
            )
            return False
        self.pause_for_human_review(
            "Orchestrator", log.describe_error(error), current, current
        )
        return False


def run_to_end(self: AgentOrchestrator) -> None:
    from orchestrator.memory import memory_retro

    self.load_config_and_state()
    self._require_known_state()
    memory_retro.drain_if_due(self)
    delivery = self.state.get("delivery", {})
    if self.state.get("state") == "COMPLETED" and delivery.get("delivered"):
        log.log_success("Project already delivered; nothing to continue.")
        return
    while self.state["state"] not in ["COMPLETED", "WAITING_FOR_OWNER", "FAILED"]:
        if self.consume_pause_request():
            return
        if self.state["state"] == "WAITING_FOR_DELIVERY":
            if self.state.get("delivery_confirmed"):
                return
            try:
                self.step()
            except DeliveryRepairQueued:
                continue
            except Exception as error:  # noqa: BLE001 - surfaced as a human-review pause
                failed_state = self.state.get("state", "PLANNING")
                self.pause_for_human_review(
                    "Orchestrator",
                    log.describe_error(error),
                    failed_state,
                    failed_state,
                )
                return
            self._reload_after_step()
            return
        try:
            self.step()
        except Exception as error:  # noqa: BLE001 - surfaced as a human-review pause
            failed_state = self.state.get("state", "PLANNING")
            self.pause_for_human_review(
                "Orchestrator",
                log.describe_error(error),
                failed_state,
                failed_state,
            )
            return
        if not self._reload_after_step():
            return
    if self.state["state"] == "COMPLETED":
        self._finish_completed()


def _finish_completed(self: AgentOrchestrator) -> None:
    if self.consume_pause_request():
        return
    try:
        self.step()
    except DeliveryRepairQueued:
        raise
    except Exception as error:  # noqa: BLE001 - re-raised for CLI/GUI with retry hint
        raise RuntimeError(
            f"Could not finish the completed run: {log.describe_error(error)}. "
            "Fix the cause, then use `run` to retry."
        ) from error
