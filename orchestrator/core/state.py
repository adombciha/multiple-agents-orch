from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

from orchestrator.core import (
    agent_runtime,
    approval,
    state_store,
    workflow_control,
    worktree,
)
from orchestrator.core.config import DEFAULT_CONFIG
from orchestrator.core.types import OrchestratorConfig, RunState
from orchestrator.delivery import delivery_preview

# Counters and route memory kept per task id.
PER_TASK_STATE_KEYS = (
    "task_developer_calls",
    "task_contract_failures",
    "task_error_signatures",
    "task_failed_model_routes",
    "task_developer_promotions",
    "task_backend_overrides",
    "task_first_routes",
    "task_deliveries",
    "task_last_routes",
)


class AgentOrchestrator:
    _test_progress: dict[str, Any] | None = None
    _last_delivery: tuple[str, str, str | None] | None = None
    _last_route_meta: dict[str, Any] | None = None
    _ollama_chat_attempts: int = 0
    _agy_call_attempts: int = 0
    _resolved_cloud_model: str | None = None
    _local_model_activity: dict[str, Any] | None = None
    _ollama_no_think_models: set[str]
    _installed_ollama_models_cache: tuple[float, set[str]] | None = None
    _ollama_chat_models_cache: tuple[Any, ...] | None = None
    _resolved_ollama_url: str | None = None
    _router_routing_cache: dict[Any, Any] | None = None
    shows_local_model_activity: bool = True

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace

        # Check if we are in a git repository
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--is-inside-work-tree"],
                cwd=self.workspace,
                capture_output=True,
                text=True,
            )
            self.has_git = result.returncode == 0 and result.stdout.strip() == "true"
        except OSError:
            self.has_git = False

        self.base_branch = "master"
        if self.has_git:
            try:
                result = subprocess.run(
                    ["git", "branch", "--show-current"],
                    cwd=self.workspace,
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0 and result.stdout.strip():
                    self.base_branch = result.stdout.strip()
                else:
                    self.base_branch = "HEAD"
            except OSError:
                self.base_branch = "HEAD"
        if self.has_git:
            run_name = re.sub(
                r"[^A-Za-z0-9._-]+", "-", f"{workspace.name}-{self.base_branch}"
            ).strip("-")
            self.ai_dir = workspace / f".ai-company-{run_name}"
        else:
            self.ai_dir = workspace / ".ai-company"
        self.config_path = self.ai_dir / "config.json"
        self.state_path = self.ai_dir / "state.json"
        self.status_path = self.ai_dir / "status.json"
        self.execution_lock_path = self.ai_dir / "run.lock"
        self._execution_lock_owner: tuple[int, int] | None = None
        self._execution_lock_depth = 0
        self.pause_request_path = self.ai_dir / "pause_request.json"
        self.delivery_preview_path = self.ai_dir / "delivery_preview.md"
        self.merge_failure_path = self.ai_dir / "merge_failure.md"
        self.run_log_path = self.ai_dir / "run.log"

        # Files for data sharing
        self.request_path = self.ai_dir / "request.md"
        self.requirements_json_path = self.ai_dir / "requirements.json"
        self.requirements_path = self.ai_dir / "requirements.md"
        self.plan_path = self.ai_dir / "implementation_plan.md"
        self.action_items_path = self.ai_dir / "action_items.json"
        self.agent_context_path = self.ai_dir / "agent_context.json"
        self.reviewer_output_json_path = self.ai_dir / "reviewer_output.json"
        self.reviewer_output_path = self.ai_dir / "reviewer_output.md"
        self.developer_output_path = self.ai_dir / "developer_output.md"
        self.test_results_path = self.ai_dir / "test_results.txt"
        self.qa_report_path = self.ai_dir / "qa_report.md"
        self.human_report_path = self.ai_dir / "human_report.md"
        self.meeting_memory_path = self.ai_dir / "meeting_memory.md"
        self.specialist_review_path = self.ai_dir / "specialist_reviews.md"
        self.final_report_path = self.ai_dir / "final_report.md"

        self.config: OrchestratorConfig = deepcopy(DEFAULT_CONFIG)
        self.explicit_backends: set[str] = set()
        self.state: RunState = {
            "state": "PLANNING",
            "plan_revisions": 0,
            "code_revisions": 0,
            "model_tier_indices": {
                "developer": 0,
                "reviewer": 0,
                "manager": 0,
                "qa": 0,
            },
            "quota_exhausted_backends": {},
            "failed_model_routes": [],
            "qa_failed_model_routes": [],
            "task_failed_model_routes": {},
            "task_contract_failures": {},
            "task_developer_calls": {},
            "task_error_signatures": {},
            "task_developer_promotions": {},
            "task_backend_overrides": {},
            "tasks": [],
            "specialists": [],
            "staffing": {
                "rd": {"senior": 1, "middle": 0, "junior": 0},
                "qa": {"senior": 1, "middle": 0, "junior": 0},
            },
        }

        # Roles
        from orchestrator.roles.architect import ArchitectAgent
        from orchestrator.roles.assistant import AssistantAgent
        from orchestrator.roles.developer import DeveloperAgent
        from orchestrator.roles.devops import DevOpsAgent
        from orchestrator.roles.fae import FAEAgent
        from orchestrator.roles.integration import IntegrationAgent
        from orchestrator.roles.manager import ManagerAgent
        from orchestrator.roles.qa import QAAgent
        from orchestrator.roles.reviewer import ReviewerAgent
        from orchestrator.roles.uiux import UIUXAgent
        from orchestrator.roles.uiux_visual_review import UIUXVisualReviewAgent

        self.manager = ManagerAgent(self)
        self.architect = ArchitectAgent(self)
        self.developer = DeveloperAgent(self)
        self.qa = QAAgent(self)
        self.reviewer = ReviewerAgent(self)
        self.assistant = AssistantAgent(self)
        self.devops = DevOpsAgent(self)
        self.uiux = UIUXAgent(self)
        self.uiux_visual_review = UIUXVisualReviewAgent(self)
        self.fae = FAEAgent(self)
        self.integration = IntegrationAgent(self)

    @property
    def plan_review_path(self) -> Path:
        return self.ai_dir / "plan_review.md"

    @property
    def plan_review_json_path(self) -> Path:
        return self.ai_dir / "plan_review.json"

    def init_project(self) -> None:
        return state_store.init_project(self)

    def _preserved_run_files(self) -> dict[Path, bytes]:
        return state_store._preserved_run_files(self)

    def clear_run_artifacts(self) -> None:
        return state_store.clear_run_artifacts(self)

    def write_agent_context(self) -> None:
        return state_store.write_agent_context(self)

    def read_agent_context(self) -> dict[str, Any]:
        return state_store.read_agent_context(self)

    def _migrate_legacy_completed(self) -> None:
        return state_store._migrate_legacy_completed(self)

    def load_config_and_state(self) -> None:
        return state_store.load_config_and_state(self)

    def read_state_snapshot(self) -> dict[str, Any]:
        return state_store.read_state_snapshot(self)

    def implementation_approval_evidence(self) -> dict[str, Any]:
        return approval.implementation_approval_evidence(self)

    def implementation_file_scope(self) -> list[str]:
        return approval.implementation_file_scope(self)

    def writable_implementation_file_scope(self) -> list[str]:
        return approval.writable_implementation_file_scope(self)

    def revoke_implementation_approval(self) -> None:
        return approval.revoke_implementation_approval(self)

    def record_implementation_approval(self, decision: str) -> None:
        return approval.record_implementation_approval(self, decision)

    def prepare_implementation(self) -> dict[str, Any]:
        return approval.prepare_implementation(self)

    @staticmethod
    def owner_acceptance_required(state: Mapping[str, Any]) -> bool:
        return approval.owner_acceptance_required(state)

    def _orchestrator_owned(self, cwd: Path, relative: str) -> bool:
        return approval._orchestrator_owned(self, cwd, relative)

    def _run_written_paths(self) -> set[str]:
        return approval._run_written_paths(self)

    def existing_changes_snapshot(
        self, *, include_baseline: bool = False
    ) -> dict[str, Any]:
        return approval.existing_changes_snapshot(
            self, include_baseline=include_baseline
        )

    def present_existing_changes(self) -> dict[str, Any]:
        return approval.present_existing_changes(self)

    def accept_existing_changes(self, snapshot_id: str) -> None:
        return approval.accept_existing_changes(self, snapshot_id)

    def existing_changes_acceptance_evidence(self) -> dict[str, Any]:
        return approval.existing_changes_acceptance_evidence(self)

    def _delivery_state_fingerprint(
        self, state: Mapping[str, Any] | None = None
    ) -> str:
        return delivery_preview._delivery_state_fingerprint(self, state)

    @staticmethod
    def _git_stdout(output: str) -> str:
        return delivery_preview._git_stdout(output)

    def _check_diff_whitespace(self, baseline: str, cwd: Path) -> None:
        return delivery_preview._check_diff_whitespace(self, baseline, cwd)

    def _checked_git_output(self, args: list[str], cwd: Path) -> str:
        return delivery_preview._checked_git_output(self, args, cwd)

    @staticmethod
    def _checked_git_bytes(args: list[str], cwd: Path) -> bytes:
        return delivery_preview._checked_git_bytes(args, cwd)

    def _delivery_baseline(self, cwd: Path) -> str:
        return delivery_preview._delivery_baseline(self, cwd)

    def _delivery_workspace(self) -> Path:
        return delivery_preview._delivery_workspace(self)

    def delivery_operation(self) -> str:
        return delivery_preview.delivery_operation(self)

    @staticmethod
    def _delivery_file_content(path: Path) -> str | None:
        return delivery_preview._delivery_file_content(path)

    def _delivery_file_contents(
        self, cwd: Path, paths: list[str]
    ) -> dict[str, str | None]:
        return delivery_preview._delivery_file_contents(self, cwd, paths)

    def _preview_state_fields(self) -> dict[str, Any]:
        return delivery_preview._preview_state_fields(self)

    def _build_delivery_preview(self, operation: str = "merge") -> dict[str, Any]:
        return delivery_preview._build_delivery_preview(self, operation)

    def queue_delivery_content_repair(self, error: Exception) -> bool:
        return delivery_preview.queue_delivery_content_repair(self, error)

    def get_delivery_preview(self) -> dict[str, Any]:
        return delivery_preview.get_delivery_preview(self)

    def create_delivery_preview(self, operation: str = "merge") -> dict[str, Any]:
        return delivery_preview.create_delivery_preview(self, operation)

    def prepare_delivery_formatting(self) -> None:
        return delivery_preview.prepare_delivery_formatting(self)

    def capture_delivery_preview(self, operation: str = "merge") -> dict[str, Any]:
        return delivery_preview.capture_delivery_preview(self, operation)

    def present_delivery_preview(
        self, preview: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return delivery_preview.present_delivery_preview(self, preview)

    def mark_delivery_preview_presented(
        self, preview: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return delivery_preview.mark_delivery_preview_presented(self, preview)

    def validate_delivery_preview(
        self, preview: dict[str, Any] | None = None, operation: str | None = None
    ) -> bool:
        return delivery_preview.validate_delivery_preview(self, preview, operation)

    def validate_delivery(
        self, preview: dict[str, Any] | None = None, operation: str | None = None
    ) -> bool:
        return delivery_preview.validate_delivery(self, preview, operation)

    def confirm_delivery(
        self,
        preview: dict[str, Any] | None = None,
        operation: str | None = None,
        *,
        acceptance_reason: str = "",
    ) -> bool:
        return delivery_preview.confirm_delivery(
            self, preview, operation, acceptance_reason=acceptance_reason
        )

    def _completed_run_needs_preservation(self, state: Mapping[str, Any]) -> bool:
        return delivery_preview._completed_run_needs_preservation(self, state)

    @staticmethod
    def merge_defaults(
        defaults: Mapping[str, Any], values: Mapping[str, Any]
    ) -> dict[str, Any]:
        from orchestrator.core.config import merge_defaults

        return merge_defaults(defaults, values)

    def save_state(self) -> None:
        return state_store.save_state(self)

    def request_pause(self, *, cancel_model: bool = False) -> None:
        return workflow_control.request_pause(self, cancel_model=cancel_model)

    def check_model_cancellation(self) -> None:
        return workflow_control.check_model_cancellation(self)

    def pause_requested(self) -> bool:
        return workflow_control.pause_requested(self)

    def clear_pause_request(self) -> None:
        return workflow_control.clear_pause_request(self)

    def check_pause_at_step_boundary(self) -> bool:
        return workflow_control.check_pause_at_step_boundary(self)

    def execution_lock(self) -> AbstractContextManager[None]:
        return workflow_control.execution_lock(self)

    def relevant_target_files(self, text: str, primary: str = "") -> list[str]:
        return workflow_control.relevant_target_files(self, text, primary)

    @staticmethod
    def _resolve_pause_kind(source: str, decision_kind: str | None) -> str:
        return workflow_control._resolve_pause_kind(source, decision_kind)

    def pause_for_human_review(
        self,
        source: str,
        details: str,
        resume_state: str,
        pass_state: str,
        *,
        decision_kind: str | None = None,
    ) -> None:
        return workflow_control.pause_for_human_review(
            self, source, details, resume_state, pass_state, decision_kind=decision_kind
        )

    def consume_pause_request(self) -> bool:
        return workflow_control.consume_pause_request(self)

    def build_fix_task(
        self,
        prefix: str,
        description: str,
        target_files: list[str],
        *,
        start_index: int | None = None,
        contract_format: str = "file_blocks",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        return workflow_control.build_fix_task(
            self,
            prefix,
            description,
            target_files,
            start_index=start_index,
            contract_format=contract_format,
            task_id=task_id,
        )

    def _penalize_developers(self, penalty_levels: Iterable[str]) -> None:
        return workflow_control._penalize_developers(self, penalty_levels)

    def request_revision(
        self,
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
        return workflow_control.request_revision(
            self,
            source=source,
            feedback=feedback,
            description=description,
            prefix=prefix,
            target_files=target_files,
            resume_state=resume_state,
            pass_state=pass_state,
            counter_key=counter_key,
            escalate_backend=escalate_backend,
            penalty_levels=penalty_levels,
            check_budget=check_budget,
            reset_counter=reset_counter,
            pause_only_at_budget=pause_only_at_budget,
            log_label=log_label,
            save=save,
        )

    def escalate_to_replan_or_pause(
        self, source: str, feedback: str, resume_state: str, pass_state: str
    ) -> bool:
        return workflow_control.escalate_to_replan_or_pause(
            self, source, feedback, resume_state, pass_state
        )

    def get_windows_host_ip(self) -> str:
        return worktree.get_windows_host_ip(self)

    def agent_workspace(self) -> Path:
        return worktree.agent_workspace(self)

    def run_command(
        self,
        cmd: list[str],
        timeout: int = 1800,
        capture: bool = True,
        cwd: Path | None = None,
        progress_path: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        return worktree.run_command(
            self, cmd, timeout, capture, cwd, progress_path, env
        )

    def _run_command_with_progress(
        self,
        cmd: list[str],
        cwd: Path,
        timeout: int,
        progress_path: Path,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return worktree._run_command_with_progress(
            self, cmd, cwd, timeout, progress_path, env
        )

    def get_backend(self, role: str) -> str:
        return agent_runtime.get_backend(self, role)

    def get_active_model_for_role(self, role: str, backend: str) -> str | None:
        return agent_runtime.get_active_model_for_role(self, role, backend)

    def call_ollama(
        self,
        prompt: str,
        system_prompt: str | None = None,
        role: str = "developer",
        model: str | None = None,
        image_paths: list[str] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> str:
        return agent_runtime.call_ollama(
            self, prompt, system_prompt, role, model, image_paths, response_schema
        )

    def call_codex(
        self,
        prompt: str,
        system_prompt: str | None = None,
        role: str = "developer",
        model: str | None = None,
    ) -> str:
        return agent_runtime.call_codex(self, prompt, system_prompt, role, model)

    def call_agy(
        self,
        prompt: str,
        system_prompt: str | None = None,
        role: str = "developer",
        model: str | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> str:
        return agent_runtime.call_agy(
            self, prompt, system_prompt, role, model, response_schema
        )

    def token_fallback_model(self, role: str, error: Exception) -> str | None:
        return agent_runtime.token_fallback_model(self, role, error)

    def escalate_developer_backend(self) -> None:
        return agent_runtime.escalate_developer_backend(self)

    def maybe_hire_vendor(self, task: dict[str, Any]) -> str | None:
        return agent_runtime.maybe_hire_vendor(self, task)

    def call_manager(
        self,
        prompt: str,
        system_prompt: str | None = None,
        response_validator: Callable[[str], bool] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> str:
        return agent_runtime.call_manager(
            self, prompt, system_prompt, response_validator, response_schema
        )

    def call_agent_ollama_fallback(
        self,
        role: str,
        prompt: str,
        system_prompt: str | None = None,
        model: str | None = None,
        image_paths: list[str] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> str:
        return agent_runtime.call_agent_ollama_fallback(
            self, role, prompt, system_prompt, model, image_paths, response_schema
        )

    def _record_usage(
        self,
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
        return agent_runtime._record_usage(
            self,
            role,
            backend,
            model,
            prompt,
            system_prompt,
            output,
            started,
            image_paths,
            error,
        )

    def _call_with_usage(
        self,
        role: str,
        backend: str,
        model: str | None,
        prompt: str,
        system_prompt: str | None,
        callback: Callable[[], str],
        image_paths: list[str] | None = None,
    ) -> str:
        return agent_runtime._call_with_usage(
            self, role, backend, model, prompt, system_prompt, callback, image_paths
        )

    def _actual_model(self, backend: str, model: str | None) -> str | None:
        return agent_runtime._actual_model(self, backend, model)

    def _start_agent_call(self, role: str) -> str:
        return agent_runtime._start_agent_call(self, role)

    def _record_delivery(
        self, role: str, backend: str, model: str | None, response: str
    ) -> str:
        return agent_runtime._record_delivery(self, role, backend, model, response)

    def delivered_backend(self, role: str, default: str) -> str:
        return agent_runtime.delivered_backend(self, role, default)

    def delivery_source(self, role: str) -> dict[str, Any]:
        return agent_runtime.delivery_source(self, role)

    def save_verdict(self, role: str, path: Path, data: dict[str, Any]) -> None:
        return agent_runtime.save_verdict(self, role, path, data)

    def _get_compact_task_summary(self, role: str, prompt: str) -> str:
        return agent_runtime._get_compact_task_summary(self, role, prompt)

    def _start_task_routes(
        self,
        task_id: str | None,
        role: str,
        effective_routes: list[Any],
        ollama_candidates: list[str] | None = None,
    ) -> dict[str, Any]:
        return agent_runtime._start_task_routes(
            self, task_id, role, effective_routes, ollama_candidates
        )

    def call_role_model_routes(
        self,
        role: str,
        prompt: str,
        system_prompt: str | None = None,
        image_paths: list[str] | None = None,
        response_validator: Callable[[str], bool] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> str | None:
        return agent_runtime.call_role_model_routes(
            self,
            role,
            prompt,
            system_prompt,
            image_paths,
            response_validator,
            response_schema,
        )

    def validate_routed_response(
        self,
        role: str,
        response: str,
        response_schema: dict[str, Any] | None = None,
    ) -> None:
        return agent_runtime.validate_routed_response(
            self, role, response, response_schema
        )

    def call_agent(
        self,
        role: str,
        prompt: str,
        system_prompt: str | None = None,
        image_paths: list[str] | None = None,
        response_validator: Callable[[str], bool] | None = None,
        response_schema: dict[str, Any] | None = None,
    ) -> str:
        return agent_runtime.call_agent(
            self,
            role,
            prompt,
            system_prompt,
            image_paths,
            response_validator,
            response_schema,
        )

    def setup_worktree(self) -> None:
        return worktree.setup_worktree(self)

    def _backup_reset_worktree(self, wt_path: Path) -> Path:
        return worktree._backup_reset_worktree(self, wt_path)

    def cleanup_worktree(self, merge: bool = False, *, discard: bool = False) -> bool:
        return worktree.cleanup_worktree(self, merge, discard=discard)

    def revision_task_id(self, prefix: str, start: int | None = None) -> str:
        return worktree.revision_task_id(self, prefix, start)

    def queue_worktree_repair_task(self) -> dict[str, Any]:
        return worktree.queue_worktree_repair_task(self)

    def staffing(self, role: str) -> dict[str, int]:
        return workflow_control.staffing(self, role)

    def allocate_workers(
        self, role: str, tasks: list[dict[str, Any]]
    ) -> tuple[list[tuple[str, str]], dict[str, str]]:
        return workflow_control.allocate_workers(self, role, tasks)

    def fix_task_levels(self) -> dict[str, str]:
        return workflow_control.fix_task_levels(self)

    def consult_specialists(
        self,
        requirements: str,
        plan: str,
        context: str = "",
        roles: set[str] | None = None,
        *,
        failures: list[str] | None = None,
    ) -> str:
        return workflow_control.consult_specialists(
            self, requirements, plan, context, roles, failures=failures
        )

    def ensure_visual_review_specialist(self) -> None:
        return workflow_control.ensure_visual_review_specialist(self)

    def step_planning(self) -> None:
        self.manager.step_planning()

    def step_developing_plan(self) -> None:
        self.developer.step_developing_plan()

    def step_reviewing_plan(self) -> None:
        self.architect.step_reviewing_plan()

    def step_implementing(self) -> None:
        self.developer.step_implementing()

    def step_testing(self) -> None:
        self.qa.step_testing()

    def step_reviewing_code(self) -> None:
        self.reviewer.step_reviewing_code()

    def step_completed(self) -> None:
        self.manager.step_completed()

    def step_waiting_for_delivery(self) -> None:
        self.manager.step_waiting_for_delivery()

    def step_researching(self) -> None:
        return workflow_control.step_researching(self)

    def parse_and_write_files(
        self,
        text: str,
        allowed_files: list[str] | None = None,
        allowed_heading: str | None = None,
        allow_markdown_heading_changes: bool = False,
        dry_run: bool = False,
        validation_errors: list[str] | None = None,
    ) -> list[str]:
        return self.developer.parse_and_write_files(
            text,
            allowed_files,
            dry_run=dry_run,
            allowed_heading=allowed_heading,
            allow_markdown_heading_changes=allow_markdown_heading_changes,
            validation_errors=validation_errors,
        )

    def _require_known_state(self) -> None:
        return workflow_control._require_known_state(self)

    def _step_unlocked(self) -> bool:
        return workflow_control._step_unlocked(self)

    def step(self) -> bool:
        return workflow_control.step(self)

    def _reload_after_step(self) -> bool:
        return workflow_control._reload_after_step(self)

    def run_to_end(self) -> None:
        return workflow_control.run_to_end(self)

    def _finish_completed(self) -> None:
        return workflow_control._finish_completed(self)
