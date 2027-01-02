"""Stateful service backing the Chairman GUI HTTP endpoints."""

from __future__ import annotations

import json
import math
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from orchestrator.cli.owner_actions import (
    apply_approve,
    apply_continue,
    apply_review_decision,
)
from orchestrator.cli.run_lifecycle import (
    archive_previous_run,
    clear_run_state,
    configure_ollama,
    inline_referenced_markdown,
    new_run_state,
)
from orchestrator.core.errors import DeliveryRepairQueued
from orchestrator.core.log import log_warning
from orchestrator.core.runlock import RunLock
from orchestrator.core.state import AgentOrchestrator
from orchestrator.core.status import workflow_decision
from orchestrator.delivery import acceptance
from orchestrator.delivery.delivery_preview import delivery_snapshot_id
from orchestrator.memory import brain, role_memory
from orchestrator.staff import staff

REPORT_NAMES = {
    "review": "人工審核報告",
    "tests": "測試結果",
    "qa": "QA 報告",
    "final": "最終報告",
    "plan": "實作計畫",
    "memory": "記憶報告",
}

_delivery_snapshot_id = delivery_snapshot_id


class GuiService:
    worker_status: dict[str, str]

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace.resolve()
        self.orchestrator = AgentOrchestrator(self.workspace)
        self.csrf_token = secrets.token_urlsafe(32)
        self.operation_lock = threading.Lock()
        self.worker_lock = threading.Lock()
        self.worker: threading.Thread | None = None

    def _load(self) -> None:
        self.orchestrator.load_config_and_state()

    def _state(self) -> dict[str, Any]:
        state_path = getattr(self.orchestrator, "state_path", None)
        if state_path is None:
            state = getattr(self.orchestrator, "state", {})
            return dict(state) if isinstance(state, dict) else {}
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            state = getattr(self.orchestrator, "state", {})
            return dict(state) if isinstance(state, dict) else {}
        if not isinstance(state, dict):
            return {}
        from orchestrator.delivery import delivery as delivery_module

        checker = getattr(self.orchestrator, "_completed_run_needs_preservation", None)
        undelivered = (
            checker(state)
            if callable(checker)
            else delivery_module.is_undelivered_completed(self.orchestrator, state)
        )
        if undelivered:
            state = dict(state)
            state["state"] = "WAITING_FOR_DELIVERY"
            state.setdefault("resume_state", "WAITING_FOR_DELIVERY")
        return state

    def _run_to_decision(
        self,
        prepare: Callable[[], None] | None = None,
        started: threading.Event | None = None,
        startup_error: list[Exception] | None = None,
    ) -> None:
        try:
            with self.orchestrator.execution_lock():
                self._write_worker_status("preparing")
                if started:
                    started.set()
                if prepare:
                    try:
                        prepare()
                    except DeliveryRepairQueued:
                        pass
                self._write_worker_status("running")
                if self.orchestrator.state.get("state") != "COMPLETED":
                    self.orchestrator.run_to_end()
                self._write_worker_status("idle")
        except Exception as error:  # noqa: BLE001 - worker thread boundary; surfaced as worker status
            if started and not started.is_set() and startup_error is not None:
                startup_error.append(error)
            self._write_worker_status("failed", str(error))
            if started:
                started.set()
        finally:
            with self.worker_lock:
                self.worker = None

    def _start_worker(self, prepare: Callable[[], None] | None = None) -> bool:
        started = threading.Event()
        startup_error: list[Exception] = []
        with self.worker_lock:
            if self.worker and self.worker.is_alive():
                return False
            self.worker = threading.Thread(
                target=self._run_to_decision,
                args=(prepare, started, startup_error),
                name="orchestrator-gui-worker",
                daemon=True,
            )
            self.worker.start()
        if not started.wait(10):
            return True
        if startup_error:
            raise RuntimeError(f"Could not start workflow: {startup_error[0]}")
        return True

    def _write_worker_status(self, phase: str, error: str = "") -> None:
        self.worker_status = {"phase": phase, "error": error}
        ai_dir = getattr(self.orchestrator, "ai_dir", None)
        if ai_dir is None:
            return
        temporary = None
        try:
            ai_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=ai_dir, delete=False
            ) as handle:
                temporary = Path(handle.name)
                json.dump(self.worker_status, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, ai_dir / "gui_worker.json")
        except OSError as failure:
            self.worker_status["error"] = (
                f"{error}\nCould not persist GUI worker status: {failure}".strip()
            )
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _reports(self) -> dict[str, str]:
        files = {
            "review": self.orchestrator.human_report_path,
            "tests": self.orchestrator.test_results_path,
            "qa": self.orchestrator.qa_report_path,
            "final": self.orchestrator.final_report_path,
            "plan": self.orchestrator.plan_path,
            "memory": self.orchestrator.ai_dir / role_memory.MEMORY_REPORT_NAME,
        }
        reports = {
            name: path.read_text(encoding="utf-8", errors="replace")
            if path.exists()
            else ""
            for name, path in files.items()
        }
        # Opening a missing brain.db creates it, and a new file in the workspace
        # changes the Git impact a delivery confirmation was shown.
        if (
            self.orchestrator.config_path.exists()
            and brain._db_path(self.orchestrator).exists()
        ):
            try:
                reports["staff"] = staff.render_report(self.orchestrator)
            except Exception as error:  # noqa: BLE001 - GUI status poll; warned, report left empty
                log_warning(f"Staff report failed: {error}")
                reports["staff"] = ""
        return reports

    def _worker_is_running(self) -> bool:
        with self.worker_lock:
            return bool(self.worker and self.worker.is_alive())

    def _read_local_activity(
        self, external_lock: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        local_activity = getattr(self.orchestrator, "_local_model_activity", None)
        if local_activity is None and external_lock:
            try:
                local_activity = json.loads(
                    (self.orchestrator.ai_dir / "local_model_activity.json").read_text(
                        encoding="utf-8"
                    )
                )
                if local_activity.get("pid") != external_lock.get("pid"):
                    local_activity = None
            except (OSError, ValueError, AttributeError):
                local_activity = None
        try:
            if not (
                isinstance(local_activity, dict)
                and local_activity.get("phase") in {"waiting", "running"}
                and isinstance(local_activity.get("role"), str)
                and isinstance(local_activity.get("model"), str)
                and type(local_activity.get("started")) in {int, float}
                and math.isfinite(local_activity["started"])
                and type(local_activity.get("wait_seconds")) in {int, float}
                and math.isfinite(local_activity["wait_seconds"])
                and 0 <= local_activity["wait_seconds"] <= 300
            ):
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        return local_activity

    def status(self) -> dict[str, Any]:
        state = self._state()
        tasks = state.get("tasks", [])
        if not isinstance(tasks, list):
            tasks = []
        reports = self._reports()
        completed_tasks = sum(
            isinstance(task, dict)
            and str(task.get("status", "")).upper() in {"DONE", "COMPLETED"}
            for task in tasks
        )
        worker_running = self._worker_is_running()
        external_lock = None
        if not worker_running and getattr(self.orchestrator, "ai_dir", None):
            external_lock = RunLock.read_holder(self.orchestrator.ai_dir)
            worker_running = bool(external_lock)
        test_progress = getattr(self.orchestrator, "_test_progress", None)
        local_activity = self._read_local_activity(external_lock)
        runtime = dict(getattr(self, "worker_status", {}))
        if not runtime:
            try:
                runtime = json.loads(
                    (self.orchestrator.ai_dir / "gui_worker.json").read_text(
                        encoding="utf-8"
                    )
                )
            except (AttributeError, OSError, ValueError):
                runtime = {}
        if not worker_running and runtime.get("phase") in {"preparing", "running"}:
            runtime = {
                "phase": "failed",
                "error": "Previous GUI worker stopped; inspect the saved state before continuing.",
            }
        pause_requested = self.orchestrator.pause_requested()
        pause_status = (
            "目前步驟完成後暫停"
            if pause_requested and worker_running
            else "已暫停，等待擁有者決策"
            if state.get("state") == "WAITING_FOR_OWNER"
            else "未請求"
        )
        preview = (
            state.get("delivery_preview", {})
            if state.get("delivery_preview_presented")
            else state.get("presented_delivery_snapshot", {})
        )
        can_submit = not worker_running and (
            state.get("state") in {"COMPLETED", "FAILED"}
            or (
                state.get("state", "PLANNING") == "PLANNING"
                and not self.orchestrator.request_path.exists()
            )
        )
        decision = workflow_decision(
            state,
            can_submit=can_submit,
            busy=worker_running,
            can_cancel_model=bool(
                getattr(self.orchestrator, "_active_model_call", False)
            ),
            pause_requested=pause_requested,
            external_lock=bool(external_lock),
            git=preview,
            snapshot_id=_delivery_snapshot_id(preview)
            if isinstance(preview, dict) and preview
            else "",
        )
        next_action = decision["explanation"]
        delivery = state.get("delivery", {})
        if not isinstance(delivery, dict):
            delivery = {}
        return {
            "state": state.get("state", "PLANNING"),
            "stage": state.get("stage", state.get("state", "PLANNING")),
            "project_name": Path(
                getattr(
                    self,
                    "workspace",
                    getattr(self.orchestrator, "workspace", Path.cwd()),
                )
            ).name,
            "plan_requires_owner_approval": state.get("plan_requires_owner_approval"),
            "plan_acceptance": (
                acceptance.plan_rows(state)
                if acceptance.awaiting_plan_review(state)
                else []
            ),
            "resume_state": state.get("resume_state"),
            "pass_state": state.get("pass_state"),
            "owner_acceptance_pending": AgentOrchestrator.owner_acceptance_required(
                state
            ),
            "owner_acceptance_preview": state.get("owner_acceptance_preview", {}),
            "delivery_artifacts_prepared": state.get("delivery_artifacts_prepared"),
            "workflow_mode": state.get("workflow_mode"),
            "delivery": {
                "delivered": delivery.get("delivered"),
                "acceptance": delivery.get("acceptance", []),
                "acceptance_reason": state.get("acceptance_delivery", {}).get(
                    "reason", ""
                ),
            },
            "progress": {
                "plan_revisions": state.get("plan_revisions", 0),
                "code_revisions": state.get("code_revisions", 0),
                "tasks": tasks,
                "active_task_id": state.get("active_task_id"),
                "completed_tasks": completed_tasks,
                "total_tasks": len(tasks),
            },
            "review": {
                "source": state.get("human_review_source", ""),
                "reason": state.get("human_review_details", ""),
            },
            "pause_requested": pause_requested,
            "pause_status": pause_status,
            "delivery_confirmed": bool(state.get("delivery_confirmed")),
            "delivery_preview_presented": bool(state.get("delivery_preview_presented")),
            "presented_delivery_snapshot": state.get("presented_delivery_snapshot", {}),
            "delivery_snapshot_id": (
                _delivery_snapshot_id(preview)
                if isinstance(preview, dict) and preview
                else ""
            ),
            "git": preview,
            "review_verdicts": state.get("review_verdicts", {}),
            "qa_verdicts": state.get("qa_verdicts"),
            "tests": reports.get("tests", ""),
            "next_action": next_action,
            "workflow_decision": decision,
            "human_review_kind": state.get("human_review_kind"),
            "reports": reports,
            "can_cancel_model": bool(
                getattr(self.orchestrator, "_active_model_call", False)
            ),
            "worker_running": worker_running,
            "external_lock": external_lock,
            "local_model_activity": (
                {
                    **local_activity,
                    "elapsed_seconds": max(
                        0, int(time.monotonic() - local_activity["started"])
                    ),
                }
                if worker_running and local_activity
                else {}
            ),
            "test_progress": (
                {
                    **test_progress,
                    "elapsed_seconds": max(
                        0, int(time.monotonic() - test_progress["started"])
                    ),
                }
                if worker_running and state.get("state") == "TESTING" and test_progress
                else {}
            ),
            "worker_status": runtime,
            "can_submit": can_submit,
        }

    @contextmanager
    def _operation(self) -> Iterator[None]:
        if not self.operation_lock.acquire(blocking=False):
            raise RuntimeError("Another GUI action is already in progress.")
        try:
            yield
        finally:
            self.operation_lock.release()

    def _new_task(self, prompt: str) -> dict[str, Any]:
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("Task prompt is required.")
        if len(prompt) > 100_000:
            raise ValueError("Task prompt is too large.")

        def prepare() -> None:
            state = self._state()
            if state.get("state") not in {"PLANNING", "COMPLETED", "FAILED"} or (
                state.get("state") == "PLANNING"
                and self.orchestrator.request_path.exists()
            ):
                raise RuntimeError(
                    "A task is already running or waiting for a decision."
                )
            if self.orchestrator.state_path.exists():
                self._load()  # a fresh GUI would archive and record with default config
                if not archive_previous_run(self.orchestrator):
                    raise RuntimeError("The previous workflow could not be archived.")
            if self.orchestrator.ai_dir.exists():
                self.orchestrator.clear_run_artifacts()
            self.orchestrator.init_project()
            self.orchestrator.load_config_and_state()
            configure_ollama(self.orchestrator)
            full_prompt = inline_referenced_markdown(prompt, self.workspace)
            self.orchestrator.request_path.write_text(full_prompt, encoding="utf-8")
            self.orchestrator.state = new_run_state(
                ollama_reachable=self.orchestrator.state.get("ollama_reachable", True)
            )
            self.orchestrator.save_state()

        with self._operation():
            if self._worker_is_running():
                raise RuntimeError("A workflow worker is already running.")
            if not self._start_worker(prepare):
                raise RuntimeError("A workflow worker is already running.")
        return self.status()

    def stop(self) -> dict[str, Any]:
        state = self._state().get("state")
        if state in {
            "COMPLETED",
            "FAILED",
            "WAITING_FOR_OWNER",
            "WAITING_FOR_DELIVERY",
        }:
            raise RuntimeError("Workflow is not running.")
        if self.orchestrator.pause_requested():
            raise RuntimeError("A pause has already been requested.")
        self.orchestrator.request_pause()
        return self.status()

    def cancel_model(self) -> dict[str, Any]:
        if not self._worker_is_running() or not getattr(
            self.orchestrator, "_active_model_call", False
        ):
            raise RuntimeError("No cancellable model call is running in this GUI.")
        self.orchestrator.request_pause(cancel_model=True)
        return self.status()

    def continue_task(self, clear_route_failures: bool = False) -> dict[str, Any]:
        def prepare() -> None:
            self._load()
            if not apply_continue(self.orchestrator, clear_route_failures):
                raise RuntimeError(
                    "Developer route contract failures must be cleared before retry."
                )

        with self._operation():
            if self._worker_is_running():
                raise RuntimeError("A workflow worker is already running.")
            if not self._start_worker(prepare):
                raise RuntimeError("A workflow worker is already running.")
        return self.status()

    def approve(self) -> dict[str, Any]:
        def prepare() -> None:
            self._load()
            if self.orchestrator.state.get("state") != "WAITING_FOR_OWNER":
                raise RuntimeError("Workflow is not waiting for owner approval.")
            if not apply_approve(self.orchestrator):
                raise RuntimeError(
                    "Developer route contract failures must be cleared before retry."
                )

        with self._operation():
            if self._worker_is_running():
                raise RuntimeError("A workflow worker is already running.")
            if not self._start_worker(prepare):
                raise RuntimeError("A workflow worker is already running.")
        return self.status()

    def review(
        self, decision: str, snapshot_id: str = "", *, plan_feedback: str | None = None
    ) -> dict[str, Any]:
        if decision not in {
            "pass",
            "revise",
            "reject",
            "preview-existing",
            "accept-existing",
        }:
            raise ValueError("Invalid review decision.")
        if plan_feedback is not None and decision != "revise":
            raise acceptance.AcceptanceError(
                "Plan feedback requires the revise decision."
            )

        def prepare() -> None:
            self._load()
            if self.orchestrator.state.get("state") != "WAITING_FOR_OWNER":
                raise RuntimeError("Workflow is not waiting for owner review.")
            if decision == "accept-existing":
                apply_review_decision(
                    self.orchestrator, decision, snapshot_id=snapshot_id
                )
            else:
                apply_review_decision(
                    self.orchestrator,
                    decision,
                    decision == "revise"
                    and self.orchestrator.state.get("code_revisions", 0)
                    >= self.orchestrator.config.get("max_revisions", 2),
                    **(
                        {"plan_feedback": plan_feedback}
                        if plan_feedback is not None
                        else {}
                    ),
                )

        with self._operation():
            if self._worker_is_running():
                raise RuntimeError("A workflow worker is already running.")
            if decision in {"reject", "preview-existing"}:
                with self.orchestrator.execution_lock():
                    prepare()
            elif not self._start_worker(prepare):
                raise RuntimeError("A workflow worker is already running.")
        return self.status()

    def reset(self, *, keep_request: bool = False) -> dict[str, Any]:
        with self._operation():
            if self._worker_is_running():
                raise RuntimeError("A workflow worker is already running.")
            with self.orchestrator.execution_lock():
                self._load()
                if keep_request and self.orchestrator.state.get("state") != "FAILED":
                    raise RuntimeError(
                        "Only a failed workflow can be sent back to planning here."
                    )
                clear_run_state(
                    self.orchestrator,
                    "PLANNING",
                    discard_worktree=True,
                    reason="reject" if keep_request else "reset",
                )
                if not keep_request and self.orchestrator.request_path.exists():
                    self.orchestrator.request_path.unlink()
                self.orchestrator.save_state()
        return self.status()

    def acceptance_action(
        self,
        action: str,
        snapshot_id: str,
        *,
        criterion_ids: list[str],
        status: str,
        reason: str,
    ) -> dict[str, Any]:
        def prepare() -> None:
            self._load()
            if self.orchestrator.state.get("state") != "WAITING_FOR_DELIVERY":
                raise acceptance.AcceptanceError(
                    "Workflow is not waiting for delivery."
                )
            if action == "verify":
                if len(criterion_ids) != 1:
                    raise acceptance.AcceptanceError(
                        "Select exactly one manual criterion."
                    )
                acceptance.record_manual(
                    self.orchestrator, snapshot_id, criterion_ids[0], status, reason
                )
            else:
                acceptance.revise(self.orchestrator, snapshot_id, criterion_ids, reason)

        if action not in {"verify", "revise"}:
            raise ValueError("Invalid acceptance action.")
        with self._operation():
            if self._worker_is_running():
                raise RuntimeError("A workflow worker is already running.")
            if action == "verify":
                with self.orchestrator.execution_lock():
                    prepare()
            elif not self._start_worker(prepare):
                raise RuntimeError("A workflow worker is already running.")
        return self.status()

    def delivery(
        self,
        confirm: bool,
        snapshot_id: str | None = None,
        *,
        acceptance_reason: str = "",
    ) -> dict[str, Any]:
        try:
            return self._delivery(confirm, snapshot_id, acceptance_reason)
        except DeliveryRepairQueued:
            with self._operation():
                if not self._start_worker(self._load):
                    raise RuntimeError("A workflow worker is already running.")
            return self.status()

    @contextmanager
    def _delivery_preview_lock(self) -> Iterator[None]:
        execution_lock = self.orchestrator.execution_lock
        lock_override = vars(self.orchestrator).get("execution_lock")
        owner: tuple[int, int] | None = (os.getpid(), threading.get_ident())

        @contextmanager
        def nested_lock() -> Iterator[None]:
            if owner == (os.getpid(), threading.get_ident()):
                yield
            else:
                with execution_lock():
                    yield

        with execution_lock():
            # Nested saves share this lock; only the outer exit releases it.
            setattr(self.orchestrator, "execution_lock", nested_lock)
            try:
                yield
            finally:
                owner = None
                if lock_override is None:
                    delattr(self.orchestrator, "execution_lock")
                else:
                    setattr(self.orchestrator, "execution_lock", lock_override)

    def _delivery(
        self, confirm: bool, snapshot_id: str | None = None, acceptance_reason: str = ""
    ) -> dict[str, Any]:
        with self._operation():
            if self._worker_is_running():
                raise RuntimeError("A workflow worker is already running.")
            if not confirm:
                with self._delivery_preview_lock():
                    self._load()
                    if self.orchestrator.state.get("state") != "WAITING_FOR_DELIVERY":
                        raise RuntimeError("Workflow is not waiting for delivery.")
                    operation = self.orchestrator.delivery_operation()
                    if self.orchestrator.manager.prepare_delivery():
                        return self.status()
                    if isinstance(
                        self.orchestrator.state.get("delivery_preview"), dict
                    ):
                        preview = self.orchestrator.get_delivery_preview()
                    else:
                        preview = self.orchestrator.create_delivery_preview(operation)
                    stored = self.orchestrator.state.get("delivery_preview")
                    if isinstance(stored, dict):
                        preview = dict(stored)
                    preview = self.orchestrator.present_delivery_preview(preview)
                    self.orchestrator.state["presented_delivery_snapshot"] = dict(
                        preview
                    )
                    self.orchestrator.save_state()
                result = self.status()
                result["delivery_confirmation_required"] = True
                return result

            def prepare() -> None:
                self._load()
                if self.orchestrator.state.get("state") != "WAITING_FOR_DELIVERY":
                    raise RuntimeError("Workflow is not waiting for delivery.")
                operation = self.orchestrator.delivery_operation()
                preview = self.orchestrator.get_delivery_preview()
                if not self.orchestrator.state.get(
                    "delivery_preview_presented"
                ) or snapshot_id != _delivery_snapshot_id(preview):
                    raise RuntimeError(
                        "Git impact changed; the confirmed snapshot does not match the displayed snapshot. Review it again."
                    )
                try:
                    self.orchestrator.confirm_delivery(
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
                    self.orchestrator.create_delivery_preview(operation)
                    self.orchestrator.state.pop("presented_delivery_snapshot", None)
                    self.orchestrator.save_state()
                    raise RuntimeError(
                        f"Delivery confirmation failed: {error} Review the new snapshot and confirm again."
                    ) from error
                self.orchestrator.step_waiting_for_delivery()

            if not self._start_worker(prepare):
                raise RuntimeError("A workflow worker is already running.")
        return self.status()
