"""Project workspace initialization, state/config persistence, and artifact cleanup."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from orchestrator.core import log
from orchestrator.core.config import DEFAULT_CONFIG
from orchestrator.core.types import OrchestratorConfig, RunState
from orchestrator.memory import role_memory

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def init_project(self: AgentOrchestrator) -> None:
    """Initializes the .ai-company folder and configuration files."""
    if self.state_path.exists():
        try:
            existing_state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if existing_state.get("state") == "WAITING_FOR_DELIVERY":
                raise RuntimeError(
                    "A workflow is waiting for delivery; its undelivered worktree must be delivered or preserved before initializing a new run."
                )
            if self._completed_run_needs_preservation(existing_state):
                raise RuntimeError(
                    "A completed run still has an undelivered worktree; its artifacts were preserved."
                )
            if existing_state.get("state") in {"COMPLETED", "FAILED"}:
                delivery = existing_state.get("delivery", {})
                if existing_state.get("state") == "COMPLETED" and (
                    not delivery.get("delivered", False)
                    and (
                        "delivery" in existing_state
                        or (self.ai_dir / "worktree").exists()
                    )
                ):
                    raise RuntimeError(
                        "A completed run still has an undelivered worktree; deliver or preserve it before initializing a new run."
                    )
                log.log_info("Clearing completed or failed workflow artifacts.")
                self.clear_run_artifacts()
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(
                "Cannot read workflow state; existing artifacts were preserved."
            ) from error
    self.ai_dir.mkdir(exist_ok=True)

    if not self.config_path.exists():
        from orchestrator.staff.scoring import _write_atomic

        _write_atomic(self.config_path, json.dumps(DEFAULT_CONFIG, indent=2))
        log.log_success(f"Created config: {self.config_path}")
    else:
        log.log_info(f"Config already exists: {self.config_path}")

    # Write initial state if not exists
    if not self.state_path.exists():
        self.save_state()
        log.log_success(f"Created state file: {self.state_path}")
    else:
        log.log_info(f"State file already exists: {self.state_path}")

    log.log_info(
        "Use 'ollama_url': 'auto' to try loopback and detect the current Windows gateway."
    )


def _preserved_run_files(self: AgentOrchestrator) -> dict[Path, bytes]:
    """Files that survive clear_run_artifacts: the config, the LLM usage log and the memory report."""
    files: dict[Path, bytes] = {}
    name = self.config.get("llm_usage_log", "llm_usage.jsonl")
    if self.config_path.exists():
        config_bytes = self.config_path.read_bytes()
        files[self.config_path] = config_bytes
        try:
            disk_name = json.loads(config_bytes.decode("utf-8")).get("llm_usage_log")
        except (ValueError, AttributeError):
            disk_name = None
        if isinstance(disk_name, str) and disk_name:
            name = disk_name
    usage = self.ai_dir / name
    if (
        usage.is_file()
        and not usage.is_symlink()
        and usage.resolve().is_relative_to(self.ai_dir.resolve())
    ):
        files[usage] = usage.read_bytes()
    report = self.ai_dir / role_memory.MEMORY_REPORT_NAME
    if report.is_file() and not report.is_symlink():
        files[report] = report.read_bytes()
    return files


def clear_run_artifacts(self: AgentOrchestrator) -> None:
    if self.state_path.exists():
        try:
            existing_state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeError(
                "Cannot safely clear unreadable workflow state; existing artifacts were preserved."
            ) from error
        if existing_state.get("state") == "WAITING_FOR_DELIVERY":
            raise RuntimeError(
                "The workflow is waiting for delivery; its undelivered worktree was preserved."
            )
        delivery = existing_state.get("delivery", {})
        if existing_state.get("state") == "COMPLETED" and (
            ("delivery" in existing_state and not delivery.get("delivered", False))
            or (
                "delivery" not in existing_state and (self.ai_dir / "worktree").exists()
            )
        ):
            raise RuntimeError(
                "The completed workflow has not been delivered; its artifacts were preserved."
            )
    preserved = self._preserved_run_files()
    if not self.cleanup_worktree(merge=False):
        raise RuntimeError(
            "Could not clear the worktree; run artifacts were preserved."
        )
    if self.ai_dir.exists():
        for path in self.ai_dir.iterdir():
            if path.name in {
                "config.json",
                "run.lock",
                self.execution_lock_path.name,
            }:
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
    if self.has_git:
        self.run_command(["git", "worktree", "prune"], cwd=self.workspace)
    self.ai_dir.mkdir(parents=True, exist_ok=True)
    for path, data in preserved.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    self.state = {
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
        "tasks": [],
        "specialists": [],
        "failed_model_routes": [],
        "qa_failed_model_routes": [],
        "task_failed_model_routes": {},
        "task_contract_failures": {},
        "task_developer_calls": {},
        "task_error_signatures": {},
        "task_developer_promotions": {},
        "task_backend_overrides": {},
        "staffing": {
            "rd": {"senior": 1, "middle": 0, "junior": 0},
            "qa": {"senior": 1, "middle": 0, "junior": 0},
        },
    }


def write_agent_context(self: AgentOrchestrator) -> None:
    request = (
        self.request_path.read_text(encoding="utf-8")
        if self.request_path.exists()
        else ""
    )
    stage = self.state.get("state", "PLANNING")
    contract = (
        {
            "stage": stage,
            "allowed_actions": ["modify_files"],
            "output_contract": {
                "format": "file_blocks",
                "response_must_start_with": "[FILE_START:",
                "allow_prose": False,
            },
        }
        if stage == "IMPLEMENTING"
        else {
            "stage": stage,
            "allowed_actions": ["plan_or_review"],
            "output_contract": {
                "format": "stage_prompt",
                "allow_file_blocks": False,
            },
        }
    )
    task_keys = (
        "id",
        "description",
        "complexity",
        "rd_level",
        "qa_level",
        "status",
        "target_files",
        "output_contract",
    )
    context = {
        "request": request,
        "contract": contract,
        "tasks": [
            {key: task.get(key) for key in task_keys if key in task}
            for task in self.state.get("tasks", [])
        ],
        "specialists": self.state.get("specialists", []),
    }
    self.agent_context_path.write_text(
        json.dumps(context, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )


def read_agent_context(self: AgentOrchestrator) -> dict[str, Any]:
    if self.agent_context_path.exists():
        data: dict[str, Any] = json.loads(
            self.agent_context_path.read_text(encoding="utf-8")
        )
        return data
    return {
        "request": (
            self.request_path.read_text(encoding="utf-8")
            if self.request_path.exists()
            else ""
        ),
        "tasks": self.state.get("tasks", []),
    }


def _migrate_legacy_completed(self: AgentOrchestrator) -> None:
    """Promote undelivered COMPLETED runs to WAITING_FOR_DELIVERY via one predicate (#86)."""
    if (
        self.state.get("state") != "COMPLETED"
        or self.state.get("workflow_mode") == "research"
    ):
        return
    if self.state.get("delivery") is None:
        worktree = self.ai_dir / "worktree"
        self.state["delivery"] = (
            {"delivered": False, "report_done": True, "legacy": True}
            if worktree.exists()
            else {"delivered": True, "legacy": True}
        )
    if self._completed_run_needs_preservation(self.state):
        self.state["state"] = "WAITING_FOR_DELIVERY"
        self.state.setdefault("resume_state", "WAITING_FOR_DELIVERY")
        self.save_state()


def load_config_and_state(self: AgentOrchestrator) -> None:
    """Loads configuration and state files from disk."""
    if self.config_path.exists():
        with open(self.config_path, "r", encoding="utf-8") as f:
            loaded_config = json.load(f)
    else:
        if not self.state_path.exists():
            raise FileNotFoundError("Project not initialized. Please run 'init' first.")
        loaded_config = {}
    self.explicit_backends = set(loaded_config.get("backends", {}))

    from orchestrator.core.config import merge_defaults, migrate_legacy_config

    migrated_config = migrate_legacy_config(loaded_config)
    if migrated_config != loaded_config:
        from orchestrator.staff.scoring import _write_atomic

        _write_atomic(self.config_path, json.dumps(migrated_config, indent=2))
        loaded_config = migrated_config

    self.config = cast(
        OrchestratorConfig, merge_defaults(DEFAULT_CONFIG, loaded_config)
    )

    self.state = cast(RunState, self.read_state_snapshot())
    self.state.setdefault("specialists", [])
    self.state.setdefault("staffing", {})
    self.state.setdefault("worker_assignments", {})
    self.state.setdefault("last_developer_role", "developer_senior")
    self.state.setdefault("developer_promotions", {})
    self.state.setdefault("failed_model_routes", [])
    self.state.setdefault("qa_failed_model_routes", [])
    self.state.setdefault("task_failed_model_routes", {})
    self.state.setdefault("task_contract_failures", {})
    self.state.setdefault("task_developer_calls", {})
    self.state.setdefault("task_error_signatures", {})
    self.state.setdefault("task_developer_promotions", {})
    self.state.setdefault("task_backend_overrides", {})
    for task_id, backend in list(self.state["task_backend_overrides"].items()):
        if backend in {"claude", "grok"}:
            self.state["task_backend_overrides"][task_id] = self.config["backends"][
                "developer_senior"
            ]

    self._migrate_legacy_completed()
    try:
        from orchestrator.core.status import write_snapshot

        write_snapshot(self, skip_if_unchanged=True)
    except Exception as error:  # noqa: BLE001 - snapshot is advisory; logged, state already saved
        log.log_warning(f"Could not update status snapshot: {error}")


def read_state_snapshot(self: AgentOrchestrator) -> dict[str, Any]:
    """Read the committed state without changing worker memory or run artifacts."""
    with self.state_path.open("r", encoding="utf-8") as f:
        data: dict[str, Any] = json.loads(f.read())
        return data


def save_state(self: AgentOrchestrator) -> None:
    """Atomically saves current state to state.json."""
    with self.execution_lock():
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.state_path.parent, delete=False
        ) as f:
            temp_path = Path(f.name)
            try:
                json.dump(self.state, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            except Exception:
                temp_path.unlink(missing_ok=True)
                raise
        try:
            os.replace(temp_path, self.state_path)
        finally:
            temp_path.unlink(missing_ok=True)
        try:
            from orchestrator.core.status import write_snapshot

            write_snapshot(self)
        except Exception as error:  # noqa: BLE001 - snapshot is advisory; logged, state already saved
            log.log_warning(f"Could not update status snapshot: {error}")
