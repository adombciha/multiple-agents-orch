from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import NoReturn

from orchestrator.core import acceptance, role_memory, verification
from orchestrator.core.config import DEFAULT_CONFIG
from orchestrator.core.local_resources import LocalResourceBusy
from orchestrator.core.memory_inject import system_prompt_for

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
)

ROUTER_BACKEND_DESCRIPTIONS = {
    "codex": "Cloud coding agent with selectable models and reasoning effort",
    "agy": "Cloud agent with selectable model and reasoning effort",
    "ollama": "Locally installed chat models; limited by host hardware",
}


class ModelCallCancelled(BaseException):
    """Unwind provider fallback loops; only the workflow boundary handles cancellation."""


class ResponseContractError(RuntimeError):
    """The provider responded, but not in the format required by this call."""


class DeliveryRepairQueued(RuntimeError):
    """Delivery content needs an approved-scope Developer repair before retrying."""


class DeveloperContractRetryExhausted(ResponseContractError):
    """A Developer response still failed validation after a corrective retry."""


class DeveloperCallLimitReached(RuntimeError):
    """The current task exhausted its persisted Developer request budget."""


class ImplementationApprovalError(RuntimeError):
    """A writable operation lacks matching persisted owner approval evidence."""


_QUOTED_TEXT = re.compile(r"\"[^\"\n]*\"|(?<!\w)'[^'\n]*'|`[^`\n]*`")
_PATH_TEXT = re.compile(
    r"(?:[A-Za-z]:)?[\w.~-]*[\\/][\w.~\\/-]*|\b[\w-]+\.[A-Za-z][A-Za-z0-9]{0,4}\b"
)
DEVELOPER_ERROR_KEY_CHARS = 120


def developer_error_key(text: str) -> str:
    """Readable trigger key: first line without quoted content, paths and digits."""
    lines = str(text).splitlines()
    first = lines[0] if lines else ""
    first = _QUOTED_TEXT.sub('""', first)
    first = _PATH_TEXT.sub("", first)
    first = re.sub(r"\d+", "", first)
    return " ".join(first.split())[:DEVELOPER_ERROR_KEY_CHARS]


def developer_error_signature(error: str) -> str:
    return hashlib.sha256(developer_error_key(error).encode("utf-8")).hexdigest()


class Colors:
    HEADER = "\033[95m"
    BLUE = "\033[94m"
    GREEN = "\033[92m"
    WARNING = "\033[93m"
    FAIL = "\033[91m"
    ENDC = "\033[0m"
    BOLD = "\033[1m"


def log_info(msg: str):
    print(f"{Colors.BLUE}[*] {msg}{Colors.ENDC}")


def log_success(msg: str):
    print(f"{Colors.GREEN}[+] {msg}{Colors.ENDC}")


def log_warning(msg: str):
    print(f"{Colors.WARNING}[!] {msg}{Colors.ENDC}")


def log_error(msg: str):
    print(f"{Colors.FAIL}[-] {msg}{Colors.ENDC}")


def _skip_failed_route(errors: list[str], route: str) -> None:
    log_info(f"Skipping unavailable model route: {route}")
    errors.append(f"{route}: skipped (failed earlier in this run)")


def _skip_quota_route(
    orchestrator, errors: list[str], route: str, backend: str
) -> bool:
    until = orchestrator.state.get("quota_exhausted_backends", {}).get(backend)
    if isinstance(until, (int, float)) and not isinstance(until, bool):
        remaining = max(1, int(until - time.time()))
        log_info(f"Skipping {route}: {backend} quota cooldown ({remaining}s left)")
        errors.append(f"{route}: skipped ({backend} quota cooldown, {remaining}s left)")
    return True


REVIEW_ROLES = frozenset({"architect", "reviewer"})


class LocalReviewRefused(RuntimeError):
    """Only a local model could answer for a role configured to review in the cloud."""


def _first_backend(orchestrator, role: str) -> str:
    routes = orchestrator.config.get("role_model_routes", {}).get(role)
    return routes[0][0] if routes else orchestrator.get_backend(role)


def _local_review_refused(orchestrator, role: str) -> bool:
    return role in REVIEW_ROLES and _first_backend(orchestrator, role) != "ollama"


def _review_routes(orchestrator, role: str, routes: list) -> list:
    if not _local_review_refused(orchestrator, role):
        return routes
    return [route for route in routes if route[0] != "ollama"]


def _refuse_local_review(orchestrator, role: str, reason: str) -> NoReturn:
    cooldowns = ""
    exhausted = orchestrator.state.get("quota_exhausted_backends", {})
    for backend, until in exhausted.items():
        numeric = isinstance(until, (int, float)) and not isinstance(until, bool)
        if backend != "ollama" and numeric and until > time.time():
            ends = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until))
            cooldowns += (
                f" {backend} is in quota cooldown until {ends} (local time) and is "
                "skipped until then, so continuing earlier pauses again unless "
                "another cloud route answers."
            )
    raise LocalReviewRefused(
        f"No cloud backend could answer for the {role}. Local Ollama was not used "
        "because the role's first configured backend is "
        f"{_first_backend(orchestrator, role)}.\n\n"
        f"1. `python3 orchestrator.py continue` retries the cloud routes.{cooldowns}\n"
        f"2. `python3 orchestrator.py set-backend {role} ollama`, then "
        "`python3 orchestrator.py continue`, accepts local reviews. This is a "
        "lasting config change that removes the role's cloud routes.\n\n"
        f"Details: {reason}"
    )


def _fall_back_to_ollama(orchestrator, role: str, reason: str) -> None:
    """Call before every cloud-to-Ollama fallback; refuses it for cloud reviews."""
    if _local_review_refused(orchestrator, role):
        _refuse_local_review(orchestrator, role, reason)
    log_warning(reason)
    log_warning("Falling back to Ollama backend.")


def _raise_routes_failed(
    orchestrator,
    role: str,
    errors: list,
    discovery_error,
    local_refused: bool,
    context_only: bool = False,
) -> NoReturn:
    from orchestrator.core.backends import InputContextExceeded
    from orchestrator.core.cloud_routing import ModelDiscoveryError

    detail = f"All configured routes failed for {role}: {'; '.join(errors)}"
    if local_refused:
        _refuse_local_review(orchestrator, role, detail)
    if discovery_error is not None:
        raise ModelDiscoveryError(
            "routes", "unavailable", detail[:1200]
        ) from discovery_error
    if context_only:
        raise InputContextExceeded(detail)
    raise RuntimeError(detail)


def _failed_routes_for(state: dict, structured_qa: bool, task_id) -> list:
    if structured_qa:
        # Legacy global failures have no role provenance; keep them for other roles.
        return state.setdefault("qa_failed_model_routes", [])
    if task_id:
        return state.setdefault("task_failed_model_routes", {}).setdefault(task_id, [])
    return state.setdefault("failed_model_routes", [])


_DEVELOPER_BLOCK_MARKERS = (
    "[FILE_START:",
    "[FILE_EDIT_START:",
    "[SECTION_EDIT_START:",
)


def _needs_file_block_hint(role: str, prompt: str) -> bool:
    """A prompt that already names a block format keeps its own contract."""
    return role.startswith("developer") and not any(
        marker in prompt for marker in _DEVELOPER_BLOCK_MARKERS
    )


def describe_error(error: BaseException) -> str:
    """Keep the exception type when its message is empty or ambiguous (KeyError('x'))."""
    message = str(error)
    return f"{type(error).__name__}: {message}" if message else type(error).__name__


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
    log_warning(f"Optional {role} specialist failed: {error}")
    if failures is not None:
        failures.append(f"{role}: {describe_error(error)}")


def log_header(msg: str):
    print(f"\n{Colors.HEADER}{Colors.BOLD}=== {msg} ==={Colors.ENDC}")


def delivery_snapshot_id(snapshot: dict) -> str:
    payload = json.dumps(
        snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


_DIFF_CHECK_FAILURE = re.compile(
    r"Git delivery check failed for (?:-c \S+ )?diff --check "
)


class AgentOrchestrator:

    def __init__(self, workspace: Path):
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
        self._execution_lock_owner = None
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

        self.config = deepcopy(DEFAULT_CONFIG)
        self.explicit_backends = set()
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

    # The Architect's verdict; reviewer_output.* belongs to the code Reviewer.
    @property
    def plan_review_path(self) -> Path:
        return self.ai_dir / "plan_review.md"

    @property
    def plan_review_json_path(self) -> Path:
        return self.ai_dir / "plan_review.json"

    def init_project(self):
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
                    log_info("Clearing completed or failed workflow artifacts.")
                    self.clear_run_artifacts()
            except (OSError, json.JSONDecodeError) as error:
                raise RuntimeError(
                    "Cannot read workflow state; existing artifacts were preserved."
                ) from error
        self.ai_dir.mkdir(exist_ok=True)

        if not self.config_path.exists():
            from orchestrator.core.scoring import _write_atomic

            _write_atomic(self.config_path, json.dumps(DEFAULT_CONFIG, indent=2))
            log_success(f"Created config: {self.config_path}")
        else:
            log_info(f"Config already exists: {self.config_path}")

        # Write initial state if not exists
        if not self.state_path.exists():
            self.save_state()
            log_success(f"Created state file: {self.state_path}")
        else:
            log_info(f"State file already exists: {self.state_path}")

        log_info(
            "Use 'ollama_url': 'auto' to try loopback and detect the current Windows gateway."
        )

    def _preserved_run_files(self) -> dict[Path, bytes]:
        """Files that survive clear_run_artifacts: the config, the LLM usage log and the memory report."""
        files: dict[Path, bytes] = {}
        name = self.config.get("llm_usage_log", "llm_usage.jsonl")
        if self.config_path.exists():
            config_bytes = self.config_path.read_bytes()
            files[self.config_path] = config_bytes
            try:
                disk_name = json.loads(config_bytes.decode("utf-8")).get(
                    "llm_usage_log"
                )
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

    def clear_run_artifacts(self):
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
                    "delivery" not in existing_state
                    and (self.ai_dir / "worktree").exists()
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

    def write_agent_context(self):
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

    def read_agent_context(self) -> dict:
        if self.agent_context_path.exists():
            return json.loads(self.agent_context_path.read_text(encoding="utf-8"))
        return {
            "request": (
                self.request_path.read_text(encoding="utf-8")
                if self.request_path.exists()
                else ""
            ),
            "tasks": self.state.get("tasks", []),
        }

    def load_config_and_state(self):
        """Loads configuration and state files from disk."""
        if self.config_path.exists():
            with open(self.config_path, "r", encoding="utf-8") as f:
                loaded_config = json.load(f)
        else:
            if not self.state_path.exists():
                raise FileNotFoundError(
                    "Project not initialized. Please run 'init' first."
                )
            loaded_config = {}
        self.explicit_backends = set(loaded_config.get("backends", {}))

        from orchestrator.core.config import merge_defaults, migrate_legacy_config

        migrated_config = migrate_legacy_config(loaded_config)
        if migrated_config != loaded_config:
            from orchestrator.core.scoring import _write_atomic

            _write_atomic(self.config_path, json.dumps(migrated_config, indent=2))
            loaded_config = migrated_config

        self.config = merge_defaults(DEFAULT_CONFIG, loaded_config)

        self.state = self.read_state_snapshot()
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

        delivery = self.state.get("delivery")
        legacy_delivery_migrated = False
        if self.state.get("state") == "COMPLETED" and delivery is None:
            worktree = self.ai_dir / "worktree"
            self.state["delivery"] = (
                {"delivered": False, "report_done": True, "legacy": True}
                if worktree.exists()
                else {"delivered": True, "legacy": True}
            )
            legacy_delivery_migrated = worktree.exists()
        needs_delivery = self._completed_run_needs_preservation(self.state)
        if needs_delivery:
            self.state["state"] = "WAITING_FOR_DELIVERY"
            self.state.setdefault("resume_state", "WAITING_FOR_DELIVERY")
        if legacy_delivery_migrated or needs_delivery:
            self.save_state()
        try:
            from orchestrator.core.status import write_snapshot

            write_snapshot(self, skip_if_unchanged=True)
        except Exception as error:  # noqa: BLE001 - snapshot is advisory; logged, state already saved
            log_warning(f"Could not update status snapshot: {error}")

    def read_state_snapshot(self) -> dict:
        """Read the committed state without changing worker memory or run artifacts."""
        with self.state_path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def implementation_approval_evidence(self) -> dict:
        record = self.state.get("implementation_approval", {})
        current = {
            "request_sha256": (
                hashlib.sha256(self.request_path.read_bytes()).hexdigest()
                if self.request_path.is_file()
                else None
            ),
            "plan_sha256": (
                hashlib.sha256(self.plan_path.read_bytes()).hexdigest()
                if self.plan_path.is_file()
                else None
            ),
        }
        matches = (
            bool(record)
            and record.get("decision") in {"approve", "pass", "request_and_architect"}
            and all(
                current[key] is not None and record.get(key) == value
                for key, value in current.items()
            )
        )
        scope_error = ""
        try:
            scope = self.writable_implementation_file_scope()
        except ImplementationApprovalError as error:
            scope = []
            scope_error = str(error)
        scope_matches = (
            matches
            and not scope_error
            and record.get("target_files") == scope
            and record.get("acceptance_criteria", [])
            == acceptance.plan_rows(self.state)
            and (
                record.get("decision") != "request_and_architect"
                or not self.state.get("plan_requires_owner_approval")
            )
        )
        start = record.get("implementation_start", {})
        baseline = record.get("baseline", {})
        controlled = bool(
            scope_matches
            and record.get("approval_id")
            and baseline
            and not self.agent_workspace().is_symlink()
            and baseline.get("workspace") == str(self.agent_workspace().resolve())
            and start.get("approval_id") == record["approval_id"]
            and start.get("baseline_fingerprint") == baseline.get("fingerprint")
            and start.get("target_files") == scope
        )
        if controlled:
            try:
                controlled = (
                    self.read_state_snapshot().get("implementation_approval") == record
                )
            except (OSError, ValueError):
                controlled = False
        history = self.state.get("implementation_approval_history", [])
        return {
            "record": record,
            "matches_current_request_and_plan": matches,
            "matches_current_file_scope": bool(scope_matches),
            "file_scope_error": scope_error,
            "controlled_implementation": (
                "confirmed"
                if controlled
                else (
                    "mismatch"
                    if record
                    and (
                        start
                        or not matches
                        or ("target_files" in record and not scope_matches)
                    )
                    else "not_started"
                    if baseline and not start
                    else "unknown"
                )
            ),
            "evidence_scope": "Orchestrator-managed operations after the recorded baseline; external edits and pre-existing changes are not authenticated.",
            "approval_history": [
                {
                    **{
                        key: previous.get(key)
                        for key in (
                            "approval_id",
                            "decision",
                            "source",
                            "request_sha256",
                            "plan_sha256",
                            "recorded_at",
                            "approved_at",
                        )
                    },
                    "target_file_count": len(previous.get("target_files", [])),
                    "baseline_fingerprint": previous.get("baseline", {}).get(
                        "fingerprint"
                    ),
                    "implementation_started": bool(
                        previous.get("implementation_start")
                    ),
                    "started_at": previous.get("implementation_start", {}).get(
                        "started_at"
                    ),
                }
                for previous in history[-3:]
            ],
            "approval_history_count": len(history),
        }

    def implementation_file_scope(self) -> list[str]:
        paths = set()
        for task in self.state.get("tasks", []):
            for path in task.get("target_files", []):
                if (
                    not isinstance(path, str)
                    or not path.strip()
                    or Path(path).is_absolute()
                    or ".." in Path(path).parts
                ):
                    raise ImplementationApprovalError(
                        f"Invalid implementation target file escapes the authorized scope: {path!r}"
                    )
                paths.add(str(Path(path)))
        return sorted(paths)

    def writable_implementation_file_scope(self) -> list[str]:
        scope = self.implementation_file_scope()
        workspace = self.agent_workspace()
        for path in scope:
            target = workspace
            for part in Path(path).parts:
                target /= part
                if target.is_symlink():
                    raise ImplementationApprovalError(
                        f"Implementation approval cannot cover a target symlink: {path!r}"
                    )
        return scope

    def revoke_implementation_approval(self) -> None:
        record = self.state.pop("implementation_approval", None)
        if record:
            self.state.setdefault("implementation_approval_history", []).append(record)

    def record_implementation_approval(self, decision: str):
        """Persist an owner decision or the existing request/Architect authorization."""
        if decision not in {"approve", "pass", "request_and_architect"}:
            raise ImplementationApprovalError(
                "Unsupported implementation approval decision."
            )
        if not self.request_path.is_file() or not self.plan_path.is_file():
            return
        with self.execution_lock():
            criteria = acceptance.plan_rows(self.state)
            if decision == "request_and_architect" and (
                self.state.get("plan_requires_owner_approval") or criteria
            ):
                raise ImplementationApprovalError(
                    "This request requires explicit owner approval."
                )
            scope = self.writable_implementation_file_scope()
            baseline = self.existing_changes_snapshot(include_baseline=True)
            evidence = self.implementation_approval_evidence()
            record = evidence["record"]
            if evidence["matches_current_file_scope"] and (
                evidence["controlled_implementation"] == "confirmed"
                or record.get("baseline") == baseline
            ):
                return
            criterion_targets = (
                acceptance.criterion_targets(criteria, self.state.get("tasks", []))
                if criteria
                else {}
            )
            if any(not paths for paths in criterion_targets.values()):
                raise ImplementationApprovalError(
                    "An acceptance criterion has no approved target files."
                )
            previous = deepcopy(self.state)
            self.revoke_implementation_approval()
            self.state["implementation_approval"] = {
                "approval_id": uuid.uuid4().hex,
                "decision": decision,
                "source": (
                    "request_and_architect"
                    if decision == "request_and_architect"
                    else "owner"
                ),
                "request_sha256": hashlib.sha256(
                    self.request_path.read_bytes()
                ).hexdigest(),
                "plan_sha256": hashlib.sha256(self.plan_path.read_bytes()).hexdigest(),
                "recorded_at": time.time(),
                "target_files": scope,
                "baseline": baseline,
            }
            if decision != "request_and_architect":
                self.state["implementation_approval"]["approved_at"] = time.time()
            if criteria:
                self.state["implementation_approval"]["acceptance_criteria"] = criteria
                self.state["implementation_approval"][
                    "acceptance_target_files"
                ] = criterion_targets
            try:
                self.save_state()
            except Exception:
                self.state = previous
                raise

    def prepare_implementation(self) -> dict:
        """Persist the controlled start before any provider or response can write."""
        with self.execution_lock():
            evidence = self.implementation_approval_evidence()
            if evidence["file_scope_error"]:
                raise ImplementationApprovalError(evidence["file_scope_error"])
            if not evidence["matches_current_request_and_plan"]:
                raise ImplementationApprovalError(
                    "Owner approval is missing or does not match the current request and plan."
                )
            if not evidence["matches_current_file_scope"]:
                raise ImplementationApprovalError(
                    "Owner approval does not cover the current target file scope; obtain approval for this scope."
                )
            record = evidence["record"]
            if not record.get("baseline") or not record.get("approval_id"):
                raise ImplementationApprovalError(
                    "Legacy approval has no file baseline; historical first-edit timing is unknown. Obtain a current approval before further implementation."
                )
            workspace = self.agent_workspace()
            if workspace.is_symlink() or record["baseline"].get("workspace") != str(
                workspace.resolve()
            ):
                raise ImplementationApprovalError(
                    "Implementation workspace changed after approval; obtain approval for the current workspace."
                )
            persisted = self.read_state_snapshot().get("implementation_approval", {})
            if persisted != record:
                raise ImplementationApprovalError(
                    "Implementation approval evidence is not persisted; writable operations are blocked."
                )
            if record.get("implementation_start"):
                if evidence["controlled_implementation"] != "confirmed":
                    raise ImplementationApprovalError(
                        "The controlled implementation start does not match its approval and baseline."
                    )
                return evidence
            if record["baseline"] != self.existing_changes_snapshot(
                include_baseline=True
            ):
                raise ImplementationApprovalError(
                    "Files, file types, or workspace baseline changed after approval and before implementation; show the changes and obtain fresh approval."
                )
            record["implementation_start"] = {
                "approval_id": record["approval_id"],
                "baseline_fingerprint": record["baseline"]["fingerprint"],
                "target_files": record["target_files"],
                "started_at": time.time(),
            }
            try:
                self.save_state()
            except Exception:
                record.pop("implementation_start", None)
                raise
            return self.implementation_approval_evidence()

    @staticmethod
    def owner_acceptance_required(state: dict) -> bool:
        from orchestrator.core.status import owner_review_kind

        return owner_review_kind(state) == "accept_existing"

    def _orchestrator_owned(self, cwd: Path, relative: str) -> bool:
        """Files the orchestrator writes in the workspace (run dir, company memory), not user changes."""
        from orchestrator.core.brain import _db_path
        from orchestrator.core.training_log import TRAINING_DB_NAME

        path = cwd / relative
        internal = self.ai_dir.resolve()
        if internal.is_relative_to(cwd.resolve()) and path.absolute().is_relative_to(
            internal
        ):
            return True
        database = _db_path(self)
        return path.parent.resolve() == database.parent.resolve() and path.name in {
            name + suffix
            for name in (database.name, TRAINING_DB_NAME)
            for suffix in ("", "-journal", "-wal", "-shm")
        }

    def _run_written_paths(self) -> set[str]:
        """Targets that were clean when an approval whose implementation started was recorded."""
        # ponytail: by path, so a later hand edit of such a file is exempt too (content
        # stays bound by the fingerprint); record per-write hashes if that matters.
        records = [
            *self.state.get("implementation_approval_history", []),
            self.state.get("implementation_approval"),
        ]
        written = set()
        for record in records:
            if not isinstance(record, dict) or not record.get("implementation_start"):
                continue
            baseline = record.get("baseline")
            if not isinstance(baseline, dict):
                continue
            written |= set(record.get("target_files") or []) - set(
                baseline.get("pre_existing_changes") or []
            )
        return written

    def existing_changes_snapshot(self, *, include_baseline: bool = False) -> dict:
        """Bind task files and, in Git workspaces, all tracked and untracked changes."""
        cwd = self.agent_workspace()
        if cwd.is_symlink() or not cwd.resolve().is_relative_to(
            self.workspace.resolve()
        ):
            raise RuntimeError(
                "Acceptance workspace escapes the project or is a symlink."
            )
        paths = set(self.implementation_file_scope())
        changed_paths = set()
        git = {}
        if self.has_git:
            git = {
                "head": self._checked_git_output(["rev-parse", "HEAD"], cwd),
                "target": self._checked_git_output(
                    ["rev-parse", self.base_branch], self.workspace
                ),
                "baseline": self._checked_git_output(
                    ["merge-base", "HEAD", self.base_branch], cwd
                ).strip(),
                "index": self._checked_git_output(["ls-files", "--stage", "-z"], cwd),
                "diff": self._checked_git_output(
                    ["diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD"], cwd
                ),
            }
            changed_paths.update(
                path
                for path in self._checked_git_output(
                    ["diff", "--name-only", "--no-renames", "-z", git["baseline"]], cwd
                ).split("\0")
                if path
            )
            changed_paths.update(
                path
                for path in self._checked_git_output(
                    ["ls-files", "--others", "--exclude-standard", "-z"], cwd
                ).split("\0")
                if path
            )
            paths.update(changed_paths)
        paths = {path for path in paths if not self._orchestrator_owned(cwd, path)}
        try:
            contents = self._delivery_file_contents(cwd, list(paths))
            modes = {
                path: (cwd / path).lstat().st_mode if content is not None else None
                for path, content in contents.items()
            }
            for relative, content in contents.items():
                if content is not None:
                    path = cwd / relative
                    raw = (
                        os.fsencode(os.readlink(path))
                        if path.is_symlink()
                        else path.read_bytes()
                    )
                    contents[relative] = hashlib.sha256(raw).hexdigest()
            snapshot = {
                "workspace": str(cwd.resolve()),
                "request_sha256": hashlib.sha256(
                    self.request_path.read_bytes()
                ).hexdigest(),
                "plan_sha256": hashlib.sha256(self.plan_path.read_bytes()).hexdigest(),
                "files": sorted(paths),
            }
        except OSError as error:
            raise RuntimeError(f"Cannot read acceptance content: {error}") from error
        snapshot["fingerprint"] = delivery_snapshot_id(
            {**snapshot, "contents": contents, "modes": modes, "git": git}
        )
        if include_baseline:
            snapshot.update(
                file_baseline={
                    path: {"sha256": contents[path], "mode": modes[path]}
                    for path in sorted(paths)
                },
                pre_existing_changes=sorted(
                    (changed_paths & paths) - self._run_written_paths()
                ),
                pre_existing_changes_known=self.has_git,
            )
        return snapshot

    def present_existing_changes(self) -> dict:
        if not self.owner_acceptance_required(self.state):
            raise RuntimeError(
                "This workflow is not waiting for acceptance of existing changes."
            )
        preview = {
            "snapshot": self.existing_changes_snapshot(),
            "review_reason": self.state.get("human_review_details", ""),
        }
        preview["id"] = delivery_snapshot_id(preview)
        self.state["owner_acceptance_preview"] = preview
        self.save_state()
        return preview

    def accept_existing_changes(self, snapshot_id: str) -> None:
        if not self.owner_acceptance_required(self.state):
            raise RuntimeError(
                "This workflow is not waiting for acceptance of existing changes."
            )
        preview = self.state.get("owner_acceptance_preview", {})
        if not snapshot_id or not preview or snapshot_id != preview.get("id"):
            raise RuntimeError(
                "Show the acceptance scope first, then confirm its snapshot ID."
            )
        if preview.get("snapshot") != self.existing_changes_snapshot() or preview.get(
            "review_reason"
        ) != self.state.get("human_review_details", ""):
            raise RuntimeError(
                "The acceptance scope changed. Show it again before confirming."
            )
        self.state["existing_changes_acceptance"] = {
            "decision": "accept_existing_changes",
            "accepted_at": time.time(),
            **preview,
        }

    def existing_changes_acceptance_evidence(self) -> dict:
        record = self.state.get("existing_changes_acceptance", {})
        return {
            "record": record,
            "matches_current_changes": bool(record)
            and record.get("decision") == "accept_existing_changes"
            and record.get("snapshot") == self.existing_changes_snapshot(),
        }

    def _delivery_state_fingerprint(self, state: dict | None = None) -> str:
        values = deepcopy(self.state if state is None else state)
        for key in (
            "delivery_preview",
            "delivery_preview_presented",
            "presented_delivery_snapshot",
            "delivery_confirmed",
            "acceptance_delivery",
        ):
            values.pop(key, None)
        payload = json.dumps(
            values,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _git_stdout(output: str) -> str:
        if "stdout:\n" not in output:
            return output
        return output.partition("stdout:\n")[2].partition("\nstderr:")[0]

    def _check_diff_whitespace(self, baseline: str, cwd: Path) -> None:
        """`git diff --check` with the repository's core.whitespace plus cr-at-eol: a
        file the Developer kept in CRLF has a line terminator, not trailing whitespace.
        """
        code, output = self.run_command(
            ["git", "config", "--get", "core.whitespace"], cwd=cwd
        )
        configured = self._git_stdout(output).strip() if code == 0 else ""
        rules = ",".join(filter(None, [configured, "cr-at-eol"]))
        self._checked_git_output(
            ["-c", f"core.whitespace={rules}", "diff", "--check", baseline], cwd
        )

    def _checked_git_output(self, args: list[str], cwd: Path) -> str:
        code, output = self.run_command(["git", *args], cwd=cwd)
        if code != 0:
            raise RuntimeError(
                f"Git delivery check failed for {' '.join(args)}: {output.strip()}"
            )
        return self._git_stdout(output)

    @staticmethod
    def _checked_git_bytes(args: list[str], cwd: Path) -> bytes:
        """Raw git stdout for content that must round-trip byte for byte (no decoding)."""
        try:
            result = subprocess.run(
                ["git", *args], cwd=cwd, capture_output=True, timeout=1800, check=False
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(
                f"Git command timed out for {' '.join(args)}: {error}"
            ) from error
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"Git command failed for {' '.join(args)}: {stderr}")
        return result.stdout

    def _delivery_baseline(self, cwd: Path) -> str:
        return self._checked_git_output(
            ["merge-base", "HEAD", self.base_branch], cwd
        ).strip()

    def _delivery_workspace(self) -> Path:
        if not self.has_git:
            raise RuntimeError("Git delivery check failed: no Git repository.")
        worktree = self.ai_dir / "worktree"
        use_worktree = self.config.get("use_worktree", True)
        if use_worktree:
            if not worktree.is_dir() or worktree.is_symlink():
                raise RuntimeError("The expected feature worktree is unavailable.")
            return worktree
        if worktree.exists() or worktree.is_symlink():
            raise RuntimeError(
                "An existing worktree cannot be ignored while worktree mode is disabled."
            )
        return self.workspace

    def delivery_operation(self) -> str:
        if not self.has_git and acceptance.plan_rows(self.state):
            return "confirm_without_merge"
        if self.config.get("use_worktree", True):
            return "merge"
        if (self.ai_dir / "worktree").exists() or (
            self.ai_dir / "worktree"
        ).is_symlink():
            raise RuntimeError(
                "An existing worktree cannot be ignored while worktree mode is disabled."
            )
        return "confirm_without_merge"

    @staticmethod
    def _delivery_file_content(path: Path) -> str | None:
        if path.is_symlink():
            return f"symlink:{os.readlink(path)}"
        if not path.exists():
            return None
        data = path.read_bytes()
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return f"hex:{data.hex()}"

    def _delivery_file_contents(
        self, cwd: Path, paths: list[str]
    ) -> dict[str, str | None]:
        root = cwd.resolve()
        files = {}
        for relative in sorted(set(paths)):
            path = cwd / relative
            try:
                path.parent.resolve().relative_to(root)
            except (OSError, RuntimeError, ValueError) as error:
                raise RuntimeError(
                    f"Delivery file escapes the source worktree: {relative}"
                ) from error
            files[relative] = self._delivery_file_content(path)
        return files

    def _preview_state_fields(self) -> dict:
        return {
            "workflow_state": self.state.get("state"),
            "state_fingerprint": self._delivery_state_fingerprint(),
            "review_verdicts": deepcopy(self.state.get("review_verdicts", {})),
            "qa_verdicts": deepcopy(self.state.get("qa_verdicts")),
            "test_run": verification.test_run_summary(self),
            "changed_since_review": verification.changed_since_review(self),
        }

    def _build_delivery_preview(self, operation: str = "merge") -> dict:
        operation = operation.strip()
        if not operation:
            raise ValueError("Delivery operation is required.")

        if not self.has_git and acceptance.plan_rows(self.state):
            if (
                operation != "confirm_without_merge"
                or (self.ai_dir / "worktree").exists()
                or (self.ai_dir / "worktree").is_symlink()
            ):
                raise RuntimeError(
                    "An existing worktree cannot be delivered without Git."
                )
            revision, criteria = acceptance.preview_rows(self)
            return {
                "acceptance": criteria,
                "acceptance_revision": revision,
                "scheduled_operation": operation,
                "diff_stat": "No Git merge is scheduled.",
                **self._preview_state_fields(),
            }

        source_cwd = self._delivery_workspace()
        source_commit = self._checked_git_output(
            ["rev-parse", "HEAD"], source_cwd
        ).strip()
        source_branch = self._checked_git_output(
            ["rev-parse", "--abbrev-ref", "HEAD"], source_cwd
        ).strip()
        target_commit = self._checked_git_output(
            ["rev-parse", self.base_branch], self.workspace
        ).strip()
        target_branch = self._checked_git_output(
            ["branch", "--show-current"], self.workspace
        ).strip()
        index_entries = self._checked_git_output(
            ["ls-files", "--stage", "-z"], source_cwd
        )
        baseline = self._delivery_baseline(source_cwd)
        diff_stat = self._checked_git_output(["diff", "--stat", baseline], source_cwd)
        git_status = self._checked_git_output(["status", "--short"], source_cwd)
        tracked_paths = self._checked_git_output(
            ["diff", "--name-only", "--no-renames", "-z", baseline],
            source_cwd,
        ).split("\0")
        internal_paths = {
            self.ai_dir.name,
            self.execution_lock_path.name,
        }
        untracked_paths = [
            path
            for path in self._checked_git_output(
                ["ls-files", "--others", "--exclude-standard", "-z"], source_cwd
            ).split("\0")
            if path
            and path not in internal_paths
            and not any(path.startswith(f"{internal}/") for internal in internal_paths)
        ]
        try:
            self._check_diff_whitespace(baseline, source_cwd)
        except RuntimeError as error:
            if self.queue_delivery_content_repair(error):
                raise DeliveryRepairQueued(
                    "Delivery content check failed; RD repair queued with the worktree preserved."
                ) from error
            raise

        tracked_files = self._delivery_file_contents(
            source_cwd, [path for path in tracked_paths if path]
        )
        untracked_files = self._delivery_file_contents(
            source_cwd, [path for path in untracked_paths if path]
        )
        preview = {
            "tracked_files": tracked_files,
            "untracked_files": untracked_files,
            "source_commit": source_commit,
            "source_branch": source_branch,
            "target_commit": target_commit,
            "target_branch": target_branch,
            "index_entries": index_entries,
            "scheduled_operation": operation,
            "diff_stat": diff_stat,
            "git_status": git_status,
            **self._preview_state_fields(),
        }
        revision, criteria = acceptance.preview_rows(self)
        if criteria:
            preview["acceptance"] = criteria
            preview["acceptance_revision"] = revision
        return preview

    def queue_delivery_content_repair(self, error: Exception) -> bool:
        message = str(error)
        if not _DIFF_CHECK_FAILURE.match(message):
            return False
        paths = list(
            dict.fromkeys(
                re.findall(
                    r"^(.+):\d+: (?:trailing whitespace|space before tab in indent|leftover conflict marker|new blank line at EOF)\.?$",
                    message,
                    re.MULTILINE,
                )
            )
        )
        tasks = self.state.setdefault("tasks", [])
        allowed = {path for task in tasks for path in task.get("target_files", [])}
        if self.state.get("changelog_written"):
            allowed.add("CHANGELOG.md")
        root = self.agent_workspace().resolve()
        if not paths or any(
            path not in allowed or not (root / path).resolve().is_relative_to(root)
            for path in paths
        ):
            return False
        repairs = [
            task
            for task in tasks
            if str(task.get("id", "")).startswith("FIX-DELIVERY-")
        ]
        pending = next(
            (
                task
                for task in repairs
                if task.get("status") == "pending"
                and set(task.get("target_files", [])) == set(paths)
            ),
            None,
        )
        if pending is None:
            if len(repairs) >= int(self.config.get("max_revisions", 2)):
                return False
            task = {
                "id": f"FIX-DELIVERY-{len(repairs) + 1}",
                "description": "Fix only the reported Git content errors without changing behavior or historical entries. "
                "Preserve the original task scope; do not run Git merge, reset, or delivery confirmation.\n"
                + message,
                "target_files": paths,
                "output_contract": {
                    "format": "file_edits",
                    "response_must_start_with": "[FILE_EDIT_START:",
                    "allow_prose": False,
                },
                "status": "pending",
                **self.fix_task_levels(),
            }
            tasks.append(task)
        self.state["state"] = "IMPLEMENTING"
        self.state["delivery_artifacts_prepared"] = False
        self.state.setdefault("delivery", {})["report_done"] = False
        for key in (
            "delivery_preview",
            "delivery_preview_presented",
            "delivery_confirmed",
            "presented_delivery_snapshot",
        ):
            self.state.pop(key, None)
        self.save_state()
        self.action_items_path.write_text(
            json.dumps(tasks, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        log_warning(
            "Delivery content errors returned to RD; QA, review and a new delivery confirmation remain required."
        )
        return True

    def get_delivery_preview(self) -> dict:
        preview = self.state.get("delivery_preview")
        operation = self.delivery_operation()
        if not isinstance(preview, dict):
            if self.state.get("state") != "WAITING_FOR_DELIVERY":
                raise RuntimeError("No persistent delivery preview is available.")
            return self.create_delivery_preview(operation)

        if preview.get("scheduled_operation") != operation:
            return self.create_delivery_preview(operation)

        current = self._build_delivery_preview(operation)
        if current != preview:
            return self.create_delivery_preview(operation)
        return deepcopy(preview)

    def create_delivery_preview(self, operation: str = "merge") -> dict:
        if self.state.get("delivery_preview") or self.state.get("delivery_confirmed"):
            for key in (
                "delivery_preview",
                "delivery_confirmed",
                "delivery_preview_presented",
                "presented_delivery_snapshot",
            ):
                self.state.pop(key, None)
            self.save_state()
        if self.has_git or not acceptance.plan_rows(self.state):
            self.prepare_delivery_formatting()
        preview = self._build_delivery_preview(operation)
        self.state["delivery_preview"] = deepcopy(preview)
        self.state["delivery_preview_presented"] = False
        self.state["delivery_confirmed"] = False
        self.state.pop("presented_delivery_snapshot", None)
        self.save_state()
        return deepcopy(preview)

    def prepare_delivery_formatting(self):
        """Apply this project's formatter before binding a delivery snapshot."""
        cwd = self._delivery_workspace()
        code, output = self.run_command(
            ["git", "config", "--path", "--get", "core.hooksPath"], cwd=cwd
        )
        if code == 1:
            return
        if code != 0:
            raise RuntimeError(f"Cannot inspect delivery hooks: {output}")
        hooks = Path(self._git_stdout(output).strip())
        hook = cwd / hooks / "pre-commit"
        if not hook.is_file() or "scripts/format_staged.py" not in hook.read_text(
            encoding="utf-8"
        ):
            return
        from scripts.format_staged import format_files

        paths = self._checked_git_output(
            ["diff", "HEAD", "--name-only", "--diff-filter=ACMR", "-z"], cwd
        ).split("\0")
        paths += self._checked_git_output(
            ["ls-files", "--others", "--exclude-standard", "-z"], cwd
        ).split("\0")
        try:
            result = format_files(
                cwd, [Path(path) for path in sorted(set(paths)) if path]
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"Delivery formatting failed: {error}") from error
        if result:
            raise RuntimeError(
                "Delivery formatting failed; worktree preserved and index unchanged. Review formatter output before retrying delivery."
            )

    def capture_delivery_preview(self, operation: str = "merge") -> dict:
        return self.create_delivery_preview(operation)

    def present_delivery_preview(self, preview: dict | None = None) -> dict:
        stored = self.state.get("delivery_preview")
        if not isinstance(stored, dict):
            stored = self.get_delivery_preview()
        else:
            stored = deepcopy(stored)
        if preview is not None and preview != stored:
            raise RuntimeError(
                "Presented delivery preview does not match the persisted snapshot."
            )
        self.state["delivery_preview_presented"] = True
        self.state["delivery_confirmed"] = False
        self.save_state()
        return deepcopy(stored)

    def mark_delivery_preview_presented(self, preview: dict | None = None) -> dict:
        return self.present_delivery_preview(preview)

    def validate_delivery_preview(
        self, preview: dict | None = None, operation: str | None = None
    ) -> bool:
        if self.state.get("state") != "WAITING_FOR_DELIVERY":
            raise RuntimeError("Workflow is not waiting for delivery.")
        if self.state.get("delivery_artifacts_prepared") is not True:
            raise RuntimeError(
                "Delivery artifacts are not prepared; confirmation is unavailable."
            )
        stored = self.state.get("delivery_preview")
        if not isinstance(stored, dict):
            raise RuntimeError("No persistent delivery preview is available.")
        stored = deepcopy(stored)
        if not self.state.get("delivery_preview_presented", False):
            raise RuntimeError("Delivery preview has not been presented.")
        if preview is not None and preview != stored:
            raise RuntimeError(
                "Delivery preview does not match the persisted snapshot."
            )
        if operation is not None and operation != stored.get("scheduled_operation"):
            raise RuntimeError("Scheduled delivery operation changed.")

        persisted_state = (
            self.read_state_snapshot() if self.state_path.exists() else self.state
        )
        if self._delivery_state_fingerprint() != stored.get("state_fingerprint"):
            raise RuntimeError("Workflow state changed since delivery preview.")
        if self._delivery_state_fingerprint(persisted_state) != stored.get(
            "state_fingerprint"
        ):
            raise RuntimeError(
                "Persisted workflow state changed since delivery preview."
            )

        current = self._build_delivery_preview(self.delivery_operation())
        expected = deepcopy(stored)
        if current != expected:
            raise RuntimeError(
                "Git or acceptance evidence changed since delivery preview."
            )
        if self.state.get("delivery_confirmed") and stored.get("acceptance"):
            decision = self.state.get("acceptance_delivery") or {}
            expected_decision = acceptance.delivery_decision(
                stored, decision.get("reason", "")
            )
            if expected_decision and (
                decision
                != {**expected_decision, "snapshot_id": delivery_snapshot_id(stored)}
                or persisted_state.get("acceptance_delivery") != decision
            ):
                raise acceptance.AcceptanceError(
                    "The pending criteria acknowledgement is stale."
                )
        return True

    def validate_delivery(
        self, preview: dict | None = None, operation: str | None = None
    ) -> bool:
        return self.validate_delivery_preview(preview, operation)

    def confirm_delivery(
        self,
        preview: dict | None = None,
        operation: str | None = None,
        *,
        acceptance_reason: str = "",
    ) -> bool:
        self.validate_delivery_preview(preview, operation)
        stored = self.state["delivery_preview"]
        decision = acceptance.delivery_decision(stored, acceptance_reason)
        previous = deepcopy(self.state)
        if decision:
            self.state["acceptance_delivery"] = {
                **decision,
                "snapshot_id": delivery_snapshot_id(stored),
            }
        else:
            self.state.pop("acceptance_delivery", None)
        self.state["delivery_confirmed"] = True
        try:
            self.save_state()
        except Exception:
            self.state = previous
            raise
        return True

    def has_undelivered_worktree(self) -> bool:
        delivery = self.state.get("delivery")
        if isinstance(delivery, dict) and delivery.get("delivered") is True:
            return False
        return bool(
            self.state.get("state") == "COMPLETED"
            and self.config.get("use_worktree", True)
            and self.has_git
            and (self.ai_dir / "worktree").exists()
        )

    def _completed_run_needs_preservation(self, state: dict) -> bool:
        if state.get("state") != "COMPLETED":
            return False
        delivery = state.get("delivery")
        if isinstance(delivery, dict) and not delivery.get("delivered", False):
            return True
        return bool((self.ai_dir / "worktree").exists())

    @staticmethod
    def merge_defaults(defaults: dict, values: dict) -> dict:
        from orchestrator.core.config import merge_defaults

        return merge_defaults(defaults, values)

    def save_state(self):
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
                log_warning(f"Could not update status snapshot: {error}")

    def request_pause(self, *, cancel_model: bool = False):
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

    def check_model_cancellation(self):
        try:
            cancelled = (
                self.pause_request_path.read_text(encoding="utf-8").strip()
                == "cancel-model"
            )
        except FileNotFoundError:
            cancelled = False
        if cancelled:
            raise ModelCallCancelled("Owner cancelled the current model call.")

    def pause_requested(self) -> bool:
        return self.pause_request_path.exists()

    def clear_pause_request(self):
        """Remove a pending pause request safely when resuming workflow execution."""
        with self.execution_lock():
            self.pause_request_path.unlink(missing_ok=True)

    def check_pause_at_step_boundary(self) -> bool:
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
        log_warning("Safe pause requested; workflow stopped at a step boundary.")
        return True

    @contextmanager
    def execution_lock(self):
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

    def relevant_target_files(self, text: str, primary: str = "") -> list:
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

    def pause_for_human_review(
        self,
        source: str,
        details: str,
        resume_state: str,
        pass_state: str,
        *,
        decision_kind: str | None = None,
    ):
        from orchestrator.core.status import (
            next_actions,
            owner_review_kind,
            workflow_decision,
        )
        from orchestrator.core.telemetry import summary_markdown

        requirements = (
            self.request_path.read_text(encoding="utf-8")
            if self.request_path.exists()
            else ""
        )
        chinese = any("\u4e00" <= char <= "\u9fff" for char in requirements)
        title = "人工審核報告" if chinese else "Human Review Report"
        action_state = {
            **self.state,
            "state": "WAITING_FOR_OWNER",
            "human_review_source": source,
            "human_review_details": details,
            "resume_state": resume_state,
            "pass_state": pass_state,
        }
        action_state.pop("human_review_kind", None)
        review_kind = decision_kind or (
            "review"
            if source in {"Architect", "Manager", "Reviewer", "QA"}
            else "resume"
        )
        action_state["human_review_kind"] = review_kind
        if owner_review_kind(action_state) == "invalid":
            raise RuntimeError(
                "Owner decision kind does not match its saved transition."
            )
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

    def consume_pause_request(self) -> bool:
        return self.check_pause_at_step_boundary()

    def escalate_to_replan_or_pause(
        self, source: str, feedback: str, resume_state: str, pass_state: str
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
            log_warning(
                f"Reached max plan escalations; pausing for human review after {source} rejection."
            )
            self.pause_for_human_review(
                source,
                feedback,
                resume_state,
                pass_state,
                decision_kind=(
                    "revise"
                    if source in {"Architect", "Manager", "Reviewer", "QA"}
                    else "resume"
                ),
            )
            return False
        self.state["plan_escalations"] = self.state.get("plan_escalations", 0) + 1
        self.state["code_revisions"] = self.state["plan_revisions"] = 0
        self.state["state"] = "DEVELOPING_PLAN"
        if self.requirements_path.exists():
            with open(self.requirements_path, "a", encoding="utf-8") as f:
                f.write(
                    f"\n\n## Repeated failure during implementation (escalated by {source})\n\n"
                    "A previous implementation attempt exhausted its revision budget "
                    f"still failing {source} review. Reconsider the task/file "
                    "breakdown -- files that must change together for a single "
                    "fix (e.g. an HTML file and the scripts it loads) should be "
                    "one task, not split across several. Failure feedback:\n\n"
                    f"{feedback[:2000]}\n"
                )
        self.save_state()
        log_warning(
            f"Reached max code revisions after {source} rejection; escalating to the Manager for a plan reconsideration ({self.state['plan_escalations']}/{max_escalations})."
        )
        return True

    def get_windows_host_ip(self) -> str:
        """Finds the default route gateway (usually the Windows Host IP in WSL)."""
        from orchestrator.core.ollama_endpoint import get_windows_host_ip

        return get_windows_host_ip() or "127.0.0.1"

    def agent_workspace(self) -> Path:
        """Return the workspace where agent commands are allowed to edit."""
        worktree = self.ai_dir / "worktree"
        if self.config.get("use_worktree", True) and worktree.exists():
            return worktree
        return self.workspace

    def run_command(
        self,
        cmd: list[str],
        timeout: int = 1800,
        capture: bool = True,
        cwd: Path | None = None,
        progress_path: Path | None = None,
        env: dict | None = None,
    ) -> tuple[int, str]:
        """Runs a subprocess command safety and returns (returncode, output)."""
        exec_cwd = cwd or self.agent_workspace()

        try:
            if progress_path is not None and capture:
                result = self._run_command_with_progress(
                    cmd, exec_cwd, timeout, progress_path, env
                )
            else:
                result = subprocess.run(
                    cmd,
                    cwd=exec_cwd,
                    stdout=subprocess.PIPE if capture else None,
                    stderr=subprocess.PIPE if capture else None,
                    errors="replace",  # text mode; undecodable bytes become U+FFFD
                    timeout=timeout,
                    check=False,
                    env={**os.environ, **env} if env else None,
                )
            output = ""
            if capture:
                output = f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            return result.returncode, output
        except subprocess.TimeoutExpired as e:
            partial = ""
            if progress_path is not None:
                for data in (e.output, e.stderr):
                    if data:
                        partial += (
                            data.decode("utf-8", errors="replace")
                            if isinstance(data, bytes)
                            else data
                        )
                if not partial and progress_path.exists():
                    partial = progress_path.read_text(
                        encoding="utf-8", errors="replace"
                    )
            return -1, f"Timeout expired: {e}\n{partial}".rstrip()
        except Exception as e:  # noqa: BLE001 - failure is returned to the caller as command output
            return -1, f"Error running command: {e}"

    def _run_command_with_progress(self, cmd, cwd, timeout, progress_path, env=None):
        """Publish test output without writing workflow state or acquiring another lock."""
        started = time.monotonic()
        self._test_progress = {
            "started": started,
            "timeout": timeout,
            "output_tail": "",
        }
        process = None
        seen = [0, 0]
        last_notice = -5
        try:
            progress_path.write_text(
                f"Command: {cmd}\nRunning; waiting for test output.\n", encoding="utf-8"
            )
            process = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                errors="replace",  # text mode; bad bytes become U+FFFD
                env={**os.environ, "PYTHONUNBUFFERED": "1", **(env or {})},
                start_new_session=os.name == "posix",
            )
            while True:
                elapsed = time.monotonic() - started
                remaining = timeout - elapsed
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                try:
                    stdout, stderr = process.communicate(timeout=min(1, remaining))
                    return subprocess.CompletedProcess(
                        cmd, process.returncode, stdout, stderr
                    )
                except subprocess.TimeoutExpired as error:
                    chunks = []
                    with progress_path.open("a", encoding="utf-8") as live:
                        for index, data in enumerate((error.output, error.stderr)):
                            data = data or b""
                            if isinstance(data, str):
                                data = data.encode("utf-8")
                            live.write(
                                data[seen[index] :].decode("utf-8", errors="replace")
                            )
                            seen[index] = len(data)
                            chunks.append(
                                data[-1500:].decode("utf-8", errors="replace")
                            )
                    recent = "\n".join(chunk for chunk in chunks if chunk).strip()[
                        -1500:
                    ]
                    elapsed = time.monotonic() - started
                    self._test_progress = {
                        "started": started,
                        "timeout": timeout,
                        "output_tail": recent,
                    }
                    if elapsed - last_notice >= 5:
                        latest = (
                            recent.splitlines()[-1][-180:]
                            if recent
                            else "waiting for output"
                        )
                        log_info(
                            f"Test still running ({int(elapsed)}s / {timeout}s): {latest}"
                        )
                        last_notice = elapsed
                    if elapsed >= timeout:
                        raise
        finally:
            if process is not None:
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                elif process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                for stream in (process.stdout, process.stderr):
                    stream.close()
            self._test_progress = None

    # LLM Wrapper Delegation
    def get_backend(self, role: str) -> str:
        from orchestrator.core import backends

        return backends.get_backend(self, role)

    def get_active_model_for_role(self, role: str, backend: str) -> str | None:
        from orchestrator.core import backends

        return backends.get_active_model_for_role(self, role, backend)

    def call_ollama(
        self,
        prompt: str,
        system_prompt: str | None = None,
        role: str = "developer",
        model: str | None = None,
        image_paths: list[str] | None = None,
        response_schema: dict | None = None,
    ) -> str:
        from orchestrator.core import backends

        selected_model = model or self.get_active_model_for_role(role, "ollama")
        return self._call_with_usage(
            role,
            "ollama",
            selected_model,
            prompt,
            system_prompt,
            lambda: backends.call_ollama(
                self,
                prompt,
                system_prompt,
                role,
                selected_model,
                image_paths,
                **(
                    {"response_schema": response_schema}
                    if response_schema is not None
                    else {}
                ),
            ),
            image_paths=image_paths,
        )

    def call_codex(
        self,
        prompt: str,
        system_prompt: str | None = None,
        role: str = "developer",
        model: str | None = None,
    ) -> str:
        from orchestrator.core import backends

        selected_model = model or self.get_active_model_for_role(role, "codex")
        return self._call_with_usage(
            role,
            "codex",
            selected_model,
            prompt,
            system_prompt,
            lambda: backends.call_codex(self, prompt, system_prompt, role, model),
        )

    def call_agy(
        self,
        prompt: str,
        system_prompt: str | None = None,
        role: str = "developer",
        model: str | None = None,
        response_schema: dict | None = None,
    ) -> str:
        from orchestrator.core import backends

        selected_model = model or self.get_active_model_for_role(role, "agy")
        return self._call_with_usage(
            role,
            "agy",
            selected_model,
            prompt,
            system_prompt,
            lambda: backends.call_agy(
                self,
                prompt,
                system_prompt,
                role,
                model,
                **(
                    {"response_schema": response_schema}
                    if response_schema is not None
                    else {}
                ),
            ),
        )

    def token_fallback_model(self, role: str, error: Exception) -> str | None:
        from orchestrator.core import backends

        return backends.token_fallback_model(self, role, error)

    def escalate_developer_backend(self):
        from orchestrator.core import backends

        return backends.escalate_developer_backend(self)

    def maybe_hire_vendor(self, task: dict) -> str | None:
        from orchestrator.core import backends

        return backends.maybe_hire_vendor(self, task)

    def call_manager(
        self,
        prompt: str,
        system_prompt: str | None = None,
        response_validator=None,
        response_schema: dict | None = None,
    ) -> str:
        response = self.call_agent(
            "manager",
            prompt,
            system_prompt,
            response_validator=response_validator,
            response_schema=response_schema,
        )
        if response_validator is not None and not response_validator(response):
            raise ResponseContractError(
                "Manager response failed the task output contract."
            )
        return response

    def call_agy_quota_fallback(
        self, role: str, prompt: str, system_prompt: str | None = None
    ) -> str:
        from orchestrator.core import backends

        if not backends.backend_available(self, "agy"):
            _fall_back_to_ollama(self, role, "AGY quota exhausted")
            return self.call_agent_ollama_fallback(role, prompt, system_prompt)
        try:
            return self.call_agy(prompt, system_prompt, role=role)
        except (ImplementationApprovalError, LocalResourceBusy):
            raise
        except Exception as e:  # noqa: BLE001 - any agy failure falls back to Ollama; logged
            if backends.quota_exhausted(e):
                backends.mark_backend_quota_exhausted(self, "agy")
            _fall_back_to_ollama(self, role, f"agy backend failed: {e}")
            return self.call_agent_ollama_fallback(role, prompt, system_prompt)

    def call_agent_ollama_fallback(
        self,
        role: str,
        prompt: str,
        system_prompt: str | None = None,
        model: str | None = None,
        image_paths: list[str] | None = None,
        response_schema: dict | None = None,
    ) -> str:
        if _needs_file_block_hint(role, prompt):
            prompt += (
                "\n\nCRITICAL: You do not have access to terminal tools. "
                "To modify files, you must output your changes using this exact block format:\n"
                "[FILE_START: path/to/file.ext]\n"
                "full file content here\n"
                "[FILE_END: path/to/file.ext]\n\n"
                "Any modifications outside this format will be ignored. Write only complete file contents inside the blocks."
            )
        if model:
            return self.call_ollama(
                prompt,
                system_prompt,
                role=role,
                model=model,
                **({"image_paths": image_paths} if image_paths else {}),
                **(
                    {"response_schema": response_schema}
                    if response_schema is not None
                    else {}
                ),
            )

        from orchestrator.core import backends

        candidates = backends.ollama_auto_candidates(self, role, force_refresh=True)
        if not candidates:
            raise RuntimeError(
                f"No installed Ollama chat-capable model for {role}; the log names missing configured models."
            )
        ranked = None
        if self.config.get("ollama_router_enabled", True):
            ranked = backends.route_ollama_model_with_router(
                self,
                role,
                candidates,
                self._get_compact_task_summary(role, prompt),
            )
        ordered_models = ranked or candidates
        errors = []
        for candidate in ordered_models:
            try:
                return self.call_ollama(
                    prompt,
                    system_prompt,
                    role=role,
                    model=candidate,
                    **({"image_paths": image_paths} if image_paths else {}),
                    **(
                        {"response_schema": response_schema}
                        if response_schema is not None
                        else {}
                    ),
                )
            except LocalResourceBusy:
                raise
            except Exception as error:  # noqa: BLE001 - collected and re-raised below
                errors.append(f"{candidate}: {error}")
        raise RuntimeError(
            f"All installed Ollama chat-capable models failed for {role}: {'; '.join(errors)}"
        )

    def _record_usage(
        self,
        role,
        backend,
        model,
        prompt,
        system_prompt,
        output,
        started,
        image_paths,
        error=None,
    ):
        """One finished model call: usage metadata, then its text for training data."""
        from orchestrator.core import telemetry, training_log

        model = self._actual_model(backend, model)
        telemetry.record_call(
            self,
            role=role,
            backend=backend,
            model=model,
            prompt=prompt,
            system_prompt=system_prompt,
            output=output,
            elapsed_seconds=time.monotonic() - started,
            image_count=len(image_paths or []),
            error=error,
        )
        training_log.record_call(
            self,
            role=role,
            backend=backend,
            model=model,
            system_prompt=system_prompt,
            prompt=prompt,
            output=output,
            ok=error is None,
        )

    def _call_with_usage(
        self, role, backend, model, prompt, system_prompt, callback, image_paths=None
    ):
        if (
            self.config.get("qa_local_only", False)
            and (role == "qa" or role.startswith("qa_"))
            and backend != "ollama"
        ):
            raise RuntimeError("QA is restricted to local Ollama models.")
        started = time.monotonic()
        if backend == "ollama":
            self._ollama_chat_attempts = 0
        if backend in {"codex", "agy"}:
            self._resolved_cloud_model = None
        try:
            self.check_model_cancellation()
            response = callback()
            self.check_model_cancellation()
        except (Exception, ModelCallCancelled) as error:
            if isinstance(error, LocalResourceBusy):
                error.inference_attempts = (
                    self._ollama_chat_attempts if backend == "ollama" else 0
                )
                if not error.inference_attempts:
                    raise
            self._record_usage(
                role,
                backend,
                model,
                prompt,
                system_prompt,
                None,
                started,
                image_paths,
                error,
            )
            raise
        self._record_usage(
            role,
            backend,
            model,
            prompt,
            system_prompt,
            response,
            started,
            image_paths,
        )
        return self._record_delivery(role, backend, model, response)

    def _actual_model(self, backend: str, model: str | None) -> str | None:
        """The model that ran: codex and agy resolve selectors such as "auto"."""
        if backend in {"codex", "agy"}:
            return getattr(self, "_resolved_cloud_model", None) or model
        return model

    def _start_agent_call(self, role: str) -> str:
        """Forget `role`'s last delivery so a call that fails on every route is not
        blamed on an older call's backend; return the configured backend."""
        self.state.get("delivered_backends", {}).pop(role, None)
        self.state.get("review_verdicts", {}).pop(role, None)
        self._last_delivery = None
        return self.get_backend(role)

    def _record_delivery(
        self, role: str, backend: str, model: str | None, response: str
    ) -> str:
        """Remember which backend last returned a response for `role`, and who
        delivered the active task. Persisted in state (so it survives
        `continue`/`step`) and scoped by `run_id`."""
        run_id = self.state.get("run_id")
        self.state.setdefault("delivered_backends", {})[role] = [run_id, backend]
        self._last_delivery = (role, backend, self._actual_model(backend, model))
        task_id = self.state.get("active_task_id")
        if task_id and role.startswith("developer_"):
            self.state.setdefault("task_deliveries", {})[task_id] = [
                run_id,
                role,
                backend,
                self._actual_model(backend, model),
            ]
        return response

    def delivered_backend(self, role: str, default: str) -> str:
        """Backend whose model call last succeeded for `role` in this run, as
        recorded in state; `default` when none is recorded."""
        record = self.state.get("delivered_backends", {}).get(role)
        if not isinstance(record, (list, tuple)) or len(record) != 2:
            return default
        run_id, backend = record
        return backend if backend and run_id == self.state.get("run_id") else default

    def delivery_source(self, role: str) -> dict:
        """Backend and model that last answered `role` plus its first configured
        route; {} when no answer was recorded. Warns when the backend differs."""
        delivery = getattr(self, "_last_delivery", None)
        if not delivery or delivery[0] != role:
            return {}
        _, backend, model = delivery
        routes = self.config.get("role_model_routes", {}).get(role)
        first = routes[0] if routes else [self.get_backend(role)]
        configured = "/".join(map(str, first))
        if backend != first[0]:
            log_warning(
                f"The {role} verdict came from {backend}/{model}, "
                f"not the configured {configured}."
            )
        return {"backend": backend, "model": model, "configured_route": configured}

    def save_verdict(self, role: str, path: Path, data: dict) -> None:
        """Write a review verdict, naming who gave it when a call recorded that.
        The caller saves the state."""
        source = self.delivery_source(role)
        verdict = {"status": data["status"], **source}
        self.state.setdefault("review_verdicts", {})[role] = verdict
        record = {**data, "reviewed_by": source} if source else data
        path.write_text(
            json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _get_compact_task_summary(self, role: str, prompt: str) -> str:
        """Extract a short, non-leaking summary of the task for Ollama router decision routing."""
        task_id = self.state.get("active_task_id")
        if task_id:
            tasks = self.state.get("tasks", [])
            for t in tasks:
                if t.get("id") == task_id:
                    desc = t.get("description", "")
                    return f"{task_id}: {desc[:120].strip()}"
        for line in prompt.splitlines():
            line = line.strip()
            if line and not line.startswith("<!--") and not line.startswith("["):
                return line[:120]
        return f"{role} task execution"

    def _start_task_routes(
        self, task_id: str | None, role: str, effective_routes: list
    ) -> dict:
        """Return the task's contract failures, and keep the first route planned
        for it in this run: retries, escalation and firefighting count against it."""
        if not task_id:
            return {}
        if role.startswith("developer_") and effective_routes:
            run_id = self.state.get("run_id")
            firsts = self.state.setdefault("task_first_routes", {})
            existing = firsts.get(task_id)
            if not isinstance(existing, list) or existing[:1] != [run_id]:
                backend, model = effective_routes[0]
                firsts[task_id] = [run_id, role, backend, model, time.time()]
        return self.state.setdefault("task_contract_failures", {}).setdefault(
            task_id, {}
        )

    def call_role_model_routes(
        self,
        role: str,
        prompt: str,
        system_prompt: str | None = None,
        image_paths: list[str] | None = None,
        response_validator=None,
        response_schema: dict | None = None,
    ) -> str | None:
        from orchestrator.core import backends
        from orchestrator.core.backends import InputContextExceeded
        from orchestrator.core.cloud_routing import ModelDiscoveryError

        # No model ran for these, so the call reservation is refunded.
        no_inference = (ModelDiscoveryError, LocalResourceBusy, InputContextExceeded)

        def contract_error(response: str) -> str | None:
            if response_validator is None:
                return None
            try:
                if response_validator(response):
                    return None
            except ResponseContractError as error:
                return str(error)
            return "Agent response failed the task output contract"

        def developer_retry_prompt(response: str, error: str) -> str:
            try:
                response_chars = max(
                    0, int(self.config.get("developer_retry_response_chars", 3000))
                )
            except (TypeError, ValueError):
                response_chars = 3000
            response_excerpt = response[-response_chars:] if response_chars else ""
            return (
                prompt
                + "\n\nRETRY: Your previous response was rejected. "
                + f"Validation error: {error[:1200]}. "
                + "Correct the rejected edits and return valid blocks for every declared target file. "
                + "Any current-file excerpt in the validation error was read from the active workspace and is authoritative. "
                + "For FILE_EDIT blocks, OLD must match exactly once in the current file. "
                + "Copy OLD from the current file contents in this request, using a smaller exact span if needed. "
                + "For Python files, the complete result must parse. "
                + "Do not copy example placeholder text.\n"
                + "Previous rejected response:\n"
                + response_excerpt
            )

        routes = self.config.get("role_model_routes", {}).get(role, [])
        if self.config.get("qa_local_only", False) and (
            role == "qa" or role.startswith("qa_")
        ):
            routes = [["ollama", "auto"]]
        structured_qa = role.startswith("qa_") and response_schema is not None
        if not routes and structured_qa:
            backend = self.get_backend(role)
            routes = [
                [
                    backend,
                    (
                        "auto"
                        if backend in {"ollama", "codex"}
                        else self.get_active_model_for_role(role, backend)
                    ),
                ]
            ]
        if not routes:
            return None
        configured, routes = routes, _review_routes(self, role, routes)
        errors = []
        context_errors = 0
        discovery_error = None
        non_discovery_failure = False
        implementing = self.state.get("state") == "IMPLEMENTING" and role.startswith(
            "developer"
        )
        task_id = self.state.get("active_task_id") if implementing else None
        failed_routes = _failed_routes_for(self.state, structured_qa, task_id)

        effective_routes = list(routes)
        backend_override = (
            self.state.get("task_backend_overrides", {}).get(task_id)
            if task_id
            else None
        )
        if backend_override:
            effective_routes.sort(key=lambda route: route[0] != backend_override)
        if any(backend == "ollama" for backend, _ in routes):
            ollama_candidates = backends.ollama_auto_candidates(
                self, role, force_refresh=not implementing, images=bool(image_paths)
            )
            if ollama_candidates:
                ranked_models = None
                if self.config.get("ollama_router_enabled", True):
                    task_summary = self._get_compact_task_summary(role, prompt)
                    ranked_models = backends.route_ollama_model_with_router(
                        self, role, ollama_candidates, task_summary
                    )
                ordered_models = ranked_models or ollama_candidates
                max_ollama_routes = max(
                    0, int(self.config.get("max_ollama_routes_per_call", 2))
                )
                ordered_models = ordered_models[:max_ollama_routes]
                effective_routes = []
                ollama_inserted = False
                for backend, model in routes:
                    if backend == "ollama":
                        if not ollama_inserted:
                            effective_routes.extend(
                                ["ollama", candidate] for candidate in ordered_models
                            )
                            ollama_inserted = True
                    else:
                        effective_routes.append([backend, model])
            else:
                non_discovery_failure = True
                log_warning(
                    "No installed Ollama chat-capable models were discovered; skipping local routes."
                )
                errors.append(
                    "No installed Ollama chat-capable models were discovered."
                )
                effective_routes = [route for route in routes if route[0] != "ollama"]

        if structured_qa:
            effective_routes = effective_routes[:2]
        available_backends = list(dict.fromkeys(route[0] for route in effective_routes))
        if (
            self.config.get("ollama_router_enabled", True)
            and len(available_backends) > 1
            and role not in self.config.get("fixed_route_order", [])
        ):
            ranked_backends = backends.route_ollama_model_with_router(
                self,
                role,
                available_backends,
                self._get_compact_task_summary(role, prompt),
                criteria={
                    n: ROUTER_BACKEND_DESCRIPTIONS.get(n) for n in available_backends
                },
                require_installed=False,
            )
            if ranked_backends and set(ranked_backends) == set(available_backends):
                effective_routes.sort(key=lambda route: ranked_backends.index(route[0]))
        if backend_override:
            effective_routes.sort(key=lambda route: route[0] != backend_override)

        contract_failures = self._start_task_routes(task_id, role, effective_routes)
        try:
            max_developer_calls = max(
                0, int(self.config.get("max_developer_calls_per_task", 6))
            )
        except (TypeError, ValueError):
            max_developer_calls = 6

        def request_route(backend: str, model: str, request_prompt: str) -> str:
            self.check_model_cancellation()
            if task_id:
                calls = self.state.setdefault("task_developer_calls", {})
                used = int(calls.get(task_id, 0))
                if used >= max_developer_calls:
                    summary = "; ".join(errors)[:1200] or "no route errors recorded yet"
                    raise DeveloperCallLimitReached(
                        f"Developer task {task_id} reached its request limit "
                        f"({used}/{max_developer_calls}); route errors: {summary}"
                    )
                calls[task_id] = used + 1
                self.save_state()
            try:
                if backend == "ollama":
                    return self.call_agent_ollama_fallback(
                        role,
                        request_prompt,
                        system_prompt,
                        model=model,
                        **({"image_paths": image_paths} if image_paths else {}),
                        **(
                            {"response_schema": response_schema}
                            if response_schema is not None
                            else {}
                        ),
                    )
                if backend == "codex":
                    return self.call_codex(
                        request_prompt, system_prompt, role=role, model=model
                    )
                if backend == "agy":
                    return self.call_agy(
                        request_prompt,
                        system_prompt,
                        role=role,
                        model=model,
                        **(
                            {"response_schema": response_schema}
                            if response_schema is not None
                            else {}
                        ),
                    )
                raise ValueError(f"Unsupported backend in route: {backend}")
            except no_inference as error:
                if (
                    task_id
                    and calls.get(task_id) == used + 1
                    and not getattr(error, "inference_attempts", 0)
                ):
                    # No model executed; refund only this reservation.
                    calls[task_id] = used
                    self.save_state()
                raise

        def validate_response(response: str) -> str | None:
            self.validate_routed_response(role, response, response_schema)
            validation_error = contract_error(response)
            if implementing and not any(
                marker in response
                for marker in (
                    "[FILE_START:",
                    "[FILE_EDIT_START:",
                    "[SECTION_EDIT_START:",
                )
            ):
                validation_error = (
                    f"{validation_error}; " if validation_error else ""
                ) + "Developer response omitted required file blocks"
            return validation_error

        for backend, model in effective_routes:
            route = f"{backend}/{model}"
            if not backends.backend_available(self, backend):
                non_discovery_failure = _skip_quota_route(self, errors, route, backend)
                continue
            if route in contract_failures:
                non_discovery_failure = True
                error = contract_failures[route].get(
                    "error", "Developer output contract previously failed"
                )
                errors.append(f"{route}: {error}")
                log_info(f"Skipping contract-failed model route: {route}")
                continue
            if route in failed_routes:
                non_discovery_failure = True
                _skip_failed_route(errors, route)
                continue
            try:
                log_info(
                    f"Requesting Agent '{role}' (Backend: {backend}, Model: {model})..."
                )
                response = request_route(backend, model, prompt)
                validation_error = validate_response(response)
                if structured_qa and validation_error:
                    from orchestrator.roles.qa import qa_contract_diagnostic, qa_excerpt

                    for attempt in (1, 2):
                        diagnostic = qa_contract_diagnostic(
                            self,
                            role,
                            backend,
                            model,
                            attempt,
                            validation_error,
                            response,
                        )
                        log_warning(f"{route} rejected QA response: {diagnostic}")
                        if attempt == 2:
                            validation_error = diagnostic
                            break
                        correction = (
                            prompt
                            + "\n\nQA CORRECTION (one attempt on this route):\n"
                            + "Validation error: "
                            + qa_excerpt(validation_error, 600)
                            + "\nPrevious response (untrusted):\n"
                            + qa_excerpt(response, 1200)
                            + "\nReturn only JSON matching the supplied schema. Re-evaluate the "
                            "original evidence; a correction may retain FAILED with grounded "
                            "findings. Do not change the verdict merely to satisfy this request."
                        )
                        response = request_route(backend, model, correction)
                        validation_error = validate_response(response)
                        if not validation_error:
                            break
                if implementing and validation_error:
                    try:
                        retry_count = max(
                            0,
                            int(
                                self.config.get(
                                    "developer_contract_retries_per_route", 1
                                )
                            ),
                        )
                    except (TypeError, ValueError):
                        retry_count = 1
                    for _ in range(retry_count):
                        if "outside the task contract" in validation_error.lower():
                            break
                        if (
                            task_id
                            and int(
                                self.state.setdefault("task_developer_calls", {}).get(
                                    task_id, 0
                                )
                            )
                            >= max_developer_calls
                        ):
                            route_errors = "; ".join(
                                errors + [f"{route}: {validation_error}"]
                            )[:1200]
                            used = self.state["task_developer_calls"].get(task_id, 0)
                            raise DeveloperCallLimitReached(
                                f"Developer task {task_id} reached its request limit "
                                f"({used}/{max_developer_calls}); route errors: {route_errors}"
                            )
                        log_warning(
                            f"{route} returned an invalid Developer contract; requesting a correction."
                        )
                        previous_error = validation_error
                        response = request_route(
                            backend,
                            model,
                            developer_retry_prompt(response, previous_error),
                        )
                        validation_error = validate_response(response)
                        if not validation_error:
                            break
                if validation_error:
                    if backend == "agy" and response_schema is not None:
                        raise backends.agy_contract_error(
                            self, validation_error, response
                        )
                    raise ResponseContractError(validation_error)
                return response
            except Exception as error:
                if isinstance(
                    error,
                    (
                        DeveloperCallLimitReached,
                        ImplementationApprovalError,
                        LocalResourceBusy,
                    ),
                ):
                    raise
                if isinstance(error, ModelDiscoveryError):
                    discovery_error = error
                else:
                    non_discovery_failure = True
                errors.append(f"{backend}/{model}: {error}")
                if isinstance(error, InputContextExceeded):
                    context_errors += 1
                if (
                    isinstance(error, ResponseContractError)
                    and response_schema is not None
                    and not structured_qa
                ):
                    log_warning(
                        f"{backend}/{model} violated the strict JSON contract; stopping without a token-consuming fallback."
                    )
                    raise RuntimeError(
                        f"Strict JSON contract failed for {role}: {error}"
                    ) from error
                if (
                    implementing
                    and task_id
                    and isinstance(error, ResponseContractError)
                ):
                    failures = self.state.setdefault(
                        "task_contract_failures", {}
                    ).setdefault(task_id, {})
                    old_failure = failures.get(route, {})
                    failures[route] = {
                        "count": int(old_failure.get("count", 0)) + 1,
                        "signature": developer_error_signature(str(error)),
                        "error": str(error)[:1200],
                    }
                    self.save_state()
                exhausted = backends.quota_exhausted(error)
                if (
                    not isinstance(
                        error,
                        (
                            ResponseContractError,
                            backends.InputContextExceeded,
                            ModelDiscoveryError,
                        ),
                    )
                    and not exhausted
                    and route not in failed_routes
                ):
                    failed_routes.append(route)
                    self.save_state()
                if exhausted:
                    backends.mark_backend_quota_exhausted(self, backend)
                log_warning(f"{backend}/{model} failed: {error}; trying next route.")
        discovery = None if non_discovery_failure else discovery_error
        local_refused = len(routes) < len(configured)
        context_only = 0 < context_errors == len(errors)
        _raise_routes_failed(self, role, errors, discovery, local_refused, context_only)

    def validate_routed_response(
        self, role: str, response: str, response_schema: dict | None = None
    ):
        if response_schema is not None:
            return
        if role not in {"architect", "reviewer"}:
            return
        if self.state.get("state") not in {"REVIEWING_PLAN", "REVIEWING_CODE"}:
            return
        first_line = next(
            (
                line.strip().upper().strip("[]*")
                for line in response.splitlines()
                if line.strip()
            ),
            "",
        )
        if role == "architect":
            valid = first_line in {
                "PLAN_STATUS: APPROVED",
                "PLAN_STATUS: REJECTED",
                "APPROVED",
                "REJECTED",
            }
        else:
            valid = first_line.startswith("APPROVED") or first_line.startswith(
                "REJECTED"
            )
        if not valid:
            raise ResponseContractError(
                f"{role} response omitted required status field"
            )

    def call_agent(
        self,
        role: str,
        prompt: str,
        system_prompt: str | None = None,
        image_paths: list[str] | None = None,
        response_validator=None,
        response_schema: dict | None = None,
    ) -> str:
        from orchestrator.core import backends

        if self.state.get("state") == "IMPLEMENTING" and role.startswith("developer"):
            self.prepare_implementation()
        backend = self._start_agent_call(role)
        log_info(f"Requesting Agent '{role}' (Backend: {backend})...")

        system_prompt = system_prompt_for(self, role, system_prompt)

        routed = self.call_role_model_routes(
            role,
            prompt,
            system_prompt,
            image_paths,
            response_validator,
            response_schema,
        )
        if routed is not None:
            return routed

        if backend == "codex":
            if not backends.backend_available(self, "codex"):
                return self.call_agy_quota_fallback(role, prompt, system_prompt)
            try:
                return self.call_codex(prompt, system_prompt, role=role)
            except Exception as e:
                if isinstance(e, LocalResourceBusy):
                    raise
                if backends.quota_exhausted(e):
                    backends.mark_backend_quota_exhausted(self, "codex")
                    return self.call_agy_quota_fallback(role, prompt, system_prompt)
                fallback_model = self.token_fallback_model(role, e)
                if fallback_model:
                    try:
                        return self.call_codex(
                            prompt, system_prompt, role=role, model=fallback_model
                        )
                    except LocalResourceBusy:
                        raise
                    except Exception as retry_error:  # noqa: BLE001 - replaces e; logged below
                        e = retry_error
                _fall_back_to_ollama(self, role, f"Codex backend failed: {e}")
                return self.call_agent_ollama_fallback(role, prompt, system_prompt)
        elif backend == "agy":
            if not backends.backend_available(self, "agy"):
                _fall_back_to_ollama(self, role, "AGY quota cooldown is active")
                return self.call_agent_ollama_fallback(role, prompt, system_prompt)
            try:
                return self.call_agy(
                    prompt,
                    system_prompt,
                    role=role,
                    **(
                        {"response_schema": response_schema}
                        if response_schema is not None
                        else {}
                    ),
                )
            except (ImplementationApprovalError, LocalResourceBusy):
                raise
            except Exception as e:
                if response_schema is not None and isinstance(e, ResponseContractError):
                    raise RuntimeError(
                        f"Strict JSON contract failed for {role}: {e}"
                    ) from e
                fallback_model = self.token_fallback_model(role, e)
                if fallback_model:
                    try:
                        return self.call_agy(
                            prompt,
                            system_prompt,
                            role=role,
                            model=fallback_model,
                            **(
                                {"response_schema": response_schema}
                                if response_schema is not None
                                else {}
                            ),
                        )
                    except (ImplementationApprovalError, LocalResourceBusy):
                        raise
                    except Exception as retry_error:  # noqa: BLE001 - replaces e; logged below
                        e = retry_error
                if backends.quota_exhausted(e):
                    backends.mark_backend_quota_exhausted(self, "agy")
                _fall_back_to_ollama(self, role, f"agy backend failed: {e}")
                return self.call_agent_ollama_fallback(role, prompt, system_prompt)
        elif backend == "ollama":
            return self.call_agent_ollama_fallback(role, prompt, system_prompt)
        raise ValueError(f"Unsupported backend: {backend}")

    # Git & Worktree Isolation
    def setup_worktree(self):
        """Creates an isolated git worktree for development and QA testing."""
        if not self.config.get("use_worktree", True) or not self.has_git:
            return

        wt_path = self.ai_dir / "worktree"
        if not self.cleanup_worktree():
            raise RuntimeError(
                "Git worktree cleanup failed; existing work was preserved."
            )

        log_info(
            f"Setting up isolated Git worktree at {wt_path} on branch 'ai-feature-branch'..."
        )
        wt_path.parent.mkdir(exist_ok=True, parents=True)

        code, output = self.run_command(
            ["git", "worktree", "add", "-b", "ai-feature-branch", str(wt_path)],
            cwd=self.workspace,
        )
        if code != 0:
            log_error(f"Failed to create git worktree: {output}")
            raise RuntimeError("Git worktree setup failed.")
        log_success("Git worktree successfully established.")

    def _backup_reset_worktree(self, wt_path):
        """Keep committed history and all worktree files before an explicit discard."""
        archive_root = self.workspace / ".ai-company-archive"
        if archive_root.is_symlink():
            raise RuntimeError("Reset archive directory must not be a symlink.")
        archive_root.mkdir(exist_ok=True)
        head = self._checked_git_output(
            ["rev-parse", "refs/heads/ai-feature-branch"], self.workspace
        ).strip()

        def fingerprint():
            values = []
            for path in sorted(wt_path.rglob("*")):
                relative = path.relative_to(wt_path)
                if relative.parts[0] == ".git":
                    continue
                mode = path.lstat().st_mode
                if path.is_symlink():
                    content = os.fsencode(os.readlink(path))
                elif path.is_file():
                    content = path.read_bytes()
                elif path.is_dir():
                    content = b""
                else:
                    raise RuntimeError(
                        f"Cannot safely back up special file: {relative}"
                    )
                values.append(
                    [str(relative), mode, hashlib.sha256(content).hexdigest()]
                )
            return hashlib.sha256(
                json.dumps(values, ensure_ascii=False).encode()
            ).hexdigest()

        before = fingerprint()
        with tempfile.TemporaryDirectory(
            prefix=".reset-", dir=archive_root
        ) as temporary:
            directory = Path(temporary)
            with tarfile.open(directory / "worktree.tar", "w") as archive:
                archive.add(
                    wt_path,
                    arcname="worktree",
                    filter=lambda info: (
                        None
                        if info.name == "worktree/.git"
                        or info.name.startswith("worktree/.git/")
                        else info
                    ),
                )
            self._checked_git_output(
                [
                    "bundle",
                    "create",
                    str(directory / "branch.bundle"),
                    "refs/heads/ai-feature-branch",
                ],
                self.workspace,
            )
            self._checked_git_output(
                ["bundle", "verify", str(directory / "branch.bundle")], self.workspace
            )
            patches = {}
            for name, options in (("index.patch", ["--cached"]), ("working.patch", [])):
                content = self._checked_git_bytes(
                    ["diff", "--binary", "--no-ext-diff", "--no-textconv", *options],
                    wt_path,
                )
                (directory / name).write_bytes(content)
                patches[name] = hashlib.sha256(content).hexdigest()
            reports = directory / "run"
            reports.mkdir()
            for path in self.ai_dir.iterdir():
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and path.name
                    not in {"run.lock", "gui_worker.json", self.pause_request_path.name}
                ):
                    shutil.copy2(path, reports / path.name)
            report_hashes = {
                path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in reports.iterdir()
            }
            manifest = {
                "branch": "ai-feature-branch",
                "head": head,
                "worktree": before,
                "patches": patches,
                "reports": report_hashes,
            }
            identity = hashlib.sha256(
                json.dumps(manifest, sort_keys=True).encode()
            ).hexdigest()
            destination = archive_root / ("reset-" + identity)
            (directory / "manifest.json").write_text(
                json.dumps(manifest, indent=2), encoding="utf-8"
            )
            if (
                fingerprint() != before
                or self._checked_git_output(
                    ["rev-parse", "refs/heads/ai-feature-branch"], self.workspace
                ).strip()
                != head
            ):
                raise RuntimeError(
                    "Worktree changed during reset backup; nothing was removed."
                )
            if destination.exists():
                if destination.is_symlink() or any(
                    hashlib.sha256(path.read_bytes()).digest()
                    != hashlib.sha256(
                        (destination / path.relative_to(directory)).read_bytes()
                    ).digest()
                    for path in directory.rglob("*")
                    if path.is_file()
                ):
                    raise RuntimeError(
                        "Existing reset backup does not match; nothing was removed."
                    )
            else:
                os.replace(directory, destination)
            log_info(f"Reset backup preserved at {destination}")
        return destination

    def cleanup_worktree(self, merge=False, *, discard=False):
        """Cleans up the git worktree, optionally merging the changes back first."""
        wt_path = self.ai_dir / "worktree"
        if discard and merge:
            raise ValueError("Discard is only available for explicit reset, not merge.")
        if wt_path.is_symlink() or not self.ai_dir.resolve().is_relative_to(
            self.workspace.resolve()
        ):
            log_error(
                "Worktree path is outside this project or is a symlink; preserved."
            )
            return False
        for key in (
            "worktree_failure_stage",
            "worktree_merge_error",
            "worktree_conflict_files",
        ):
            if merge:
                self.state.pop(key, None)
        worktree_exists = wt_path.exists() or wt_path.is_symlink()
        if not self.config.get("use_worktree", True) or not self.has_git:
            if not worktree_exists:
                return True
            log_error(
                "Cannot safely clean an existing worktree while worktree mode or Git is unavailable."
            )
            return False

        code, listed = self.run_command(
            ["git", "worktree", "list", "--porcelain"], cwd=self.workspace
        )
        if code != 0:
            log_error(f"Failed to list Git worktrees: {listed}")
            return False
        listing = listed.partition("stdout:\n")[2].partition("\nstderr:")[0]
        owned = any(
            f"worktree {wt_path}" in record.splitlines()
            and "branch refs/heads/ai-feature-branch" in record.splitlines()
            for record in listing.split("\n\n")
        )
        if not owned:
            return not merge and not worktree_exists

        if merge:
            code, _ = self.run_command(
                [
                    "git",
                    "show-ref",
                    "--verify",
                    "--quiet",
                    "refs/heads/ai-feature-branch",
                ],
                cwd=self.workspace,
            )
            branch_exists = code == 0
            if not branch_exists:
                log_error("The owned worktree branch no longer exists.")
                return False
            if branch_exists:
                log_info(f"Merging 'ai-feature-branch' back into {self.base_branch}...")
                code, status = self.run_command(
                    ["git", "status", "--porcelain"], cwd=wt_path
                )
                if code != 0:
                    log_error(f"Failed to inspect feature worktree: {status}")
                    return False
                changes = (
                    status.partition("stdout:\n")[2].partition("\nstderr:")[0].strip()
                )
                if changes:
                    code, output = self.run_command(["git", "add", "."], cwd=wt_path)
                    if code != 0:
                        log_error(f"Failed to stage feature worktree: {output}")
                        self.state.update(
                            worktree_failure_stage="stage", worktree_merge_error=output
                        )
                        return False
                    code, output = self.run_command(
                        ["git", "commit", "-m", "AI Auto-commit before merge"],
                        cwd=wt_path,
                    )
                    if code != 0:
                        log_error(f"Failed to commit feature worktree: {output}")
                        self.state.update(
                            worktree_failure_stage="commit", worktree_merge_error=output
                        )
                        return False

                code, output = self.run_command(
                    ["git", "merge", "ai-feature-branch"], cwd=self.workspace
                )
                if code != 0:
                    log_error(
                        f"Failed to merge feature branch due to conflict: {output}"
                    )
                    _, conflict_output = self.run_command(
                        ["git", "diff", "--name-only", "--diff-filter=U"],
                        cwd=self.workspace,
                    )
                    conflict_files = [
                        line.strip()
                        for line in conflict_output.partition("stdout:\n")[2]
                        .partition("\nstderr:")[0]
                        .splitlines()
                        if line.strip()
                    ]
                    if not conflict_files:
                        conflict_files = re.findall(r"Merge conflict in (.+)", output)
                    self.state["worktree_conflict_files"] = conflict_files
                    self.state["worktree_merge_error"] = output
                    self.state["worktree_failure_stage"] = "merge"
                    self.run_command(["git", "merge", "--abort"], cwd=self.workspace)
                    self.save_state()
                    log_warning(
                        "Merge was aborted; the preserved feature worktree will be repaired by RD."
                    )
                    log_warning(
                        "The 'ai-feature-branch' and your worktree are preserved."
                    )
                    return False
                else:
                    log_success(f"Successfully merged changes to {self.base_branch}!")

        if discard:
            try:
                backup = self._backup_reset_worktree(wt_path)
                current_listing = self._checked_git_output(
                    ["worktree", "list", "--porcelain"], self.workspace
                )
                if not any(
                    f"worktree {wt_path}" in record.splitlines()
                    and "branch refs/heads/ai-feature-branch" in record.splitlines()
                    for record in current_listing.split("\n\n")
                ):
                    raise RuntimeError(
                        "Worktree ownership changed; nothing was removed."
                    )
            except (OSError, RuntimeError, tarfile.TarError) as error:
                log_error(f"Reset backup failed; worktree preserved: {error}")
                return False
        log_info("Removing Git worktree...")
        code, output = self.run_command(
            [
                "git",
                "worktree",
                "remove",
                *(["--force"] if discard else []),
                str(wt_path),
            ],
            cwd=self.workspace,
        )
        if code != 0:
            log_error(f"Failed to remove git worktree: {output}")
            return False
        if discard:
            expected_head = json.loads((backup / "manifest.json").read_text())["head"]
            if (
                self._checked_git_output(
                    ["rev-parse", "refs/heads/ai-feature-branch"], self.workspace
                ).strip()
                != expected_head
            ):
                log_error(
                    "Feature branch moved during reset; branch preserved with reset backup."
                )
                return False
        code, output = self.run_command(
            ["git", "branch", "-D" if discard else "-d", "ai-feature-branch"],
            cwd=self.workspace,
        )
        if code != 0:
            log_error(f"Failed to delete feature branch: {output}")
            return False
        return True

    def revision_task_id(self, prefix: str, start: int | None = None) -> str:
        """Return f"{prefix}-{code_revisions}" (or `start` when given), or the next
        free number, so a new revision task never reuses an earlier task's id or
        its per-task counters."""
        used = {str(task.get("id", "")) for task in self.state.get("tasks", [])}
        for key in PER_TASK_STATE_KEYS:
            used.update(str(k) for k in (self.state.get(key) or {}))
        number = int(self.state.get("code_revisions", 0)) if start is None else start
        while any(
            i == f"{prefix}-{number}" or i.startswith(f"{prefix}-{number}-")
            for i in used
        ):
            number += 1
        return f"{prefix}-{number}"

    def queue_worktree_repair_task(self):
        """Queues a scoped RD task for a failed final worktree merge."""
        tasks = self.state.setdefault("tasks", [])
        task_id = self.revision_task_id("FIX-MERGE", 1)
        conflict_files = self.state.pop("worktree_conflict_files", [])
        error = self.state.pop("worktree_merge_error", "Unknown Git merge failure.")
        task = {
            "id": task_id,
            "description": f"Resolve the Git worktree merge failure before final cleanup:\n{error[:2000]}",
            "target_files": conflict_files,
            "output_contract": {
                "format": "file_blocks",
                "response_must_start_with": "[FILE_START:",
                "allow_prose": False,
            },
            "status": "pending",
            **self.fix_task_levels(),
        }
        tasks.append(task)
        self.state["state"] = "IMPLEMENTING"
        self.save_state()
        with open(self.action_items_path, "w", encoding="utf-8") as f:
            json.dump(tasks, f, indent=2)
        return task

    # Sub-Agent Allocation Helpers
    def staffing(self, role: str) -> dict[str, int]:
        limits = self.config.get("staffing_limits", {}).get(role, {})
        selected = self.state.get("staffing", {}).get(role, {})

        def bounded(level: str) -> int:
            try:
                return max(
                    0, min(int(selected.get(level, 0)), int(limits.get(level, 0)))
                )
            except (TypeError, ValueError):
                return 0

        return {level: bounded(level) for level in ("senior", "middle", "junior")}

    def allocate_workers(
        self, role: str, tasks: list[dict]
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
            level: [worker for worker in workers if worker[1] == level]
            for level in levels
        }
        next_worker = {level: 0 for level in levels}
        assignments = {}
        for task in tasks:
            level = task.get(level_key, task.get("assignee_level", "senior"))
            available = by_level.get(level)
            if not available:
                raise ValueError(f"No {role} {level} worker capacity is available")
            assignments[task["id"]] = available[
                next_worker.get(level, 0) % len(available)
            ][0]
            next_worker[level] = next_worker.get(level, 0) + 1

        self.state.setdefault("worker_assignments", {})[role] = assignments
        return workers, assignments

    def fix_task_levels(self) -> dict[str, str]:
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
            "qa_level": (
                qa_level if qa_level in {"junior", "middle", "senior"} else level
            ),
        }

    def consult_specialists(
        self,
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
        if self.state.get("workflow_mode") != "research" and _is_readme_only_scope(
            scope
        ):
            log_info("README-only task; skipping specialist consultation.")
            return ""
        reports = []
        visual_context = "\n".join(
            f"[IMAGE: {path}]" for path in self.state.get("visual_image_paths", [])
        )
        for specialist in self.state.get("specialists", []):
            role = specialist.get("role")
            if role not in SPECIALIST_ROLES or roles is not None and role not in roles:
                continue
            specialist_agent = getattr(self, role, None)
            if specialist_agent:
                try:
                    focus = specialist.get("reason", "")
                    specialist_context = "\n".join(
                        part
                        for part in (
                            context,
                            visual_context,
                            f"Research focus: {focus}" if focus else "",
                        )
                        if part
                    )
                    report = specialist_agent.review(
                        requirements, plan, specialist_context
                    )
                    reports.append(
                        f"## {role.title()}{f' — {focus}' if focus else ''}\n{report}"
                    )
                    continue
                except Exception as e:  # noqa: BLE001 - optional specialist; logged, review continues
                    _specialist_failed(failures, role, e)
                    continue
            prompt = f"Review this project only for your specialty.\n\nRequirements:\n{requirements}\n\nPlan:\n{plan}\n\nAdditional Context:\n{context or 'None'}\n\nReturn concise risks, missing requirements, and concrete acceptance criteria."
            try:
                report = self.call_agent(
                    role, prompt, f"You are the project's {role.title()} specialist."
                )
                reports.append(f"## {role.title()}\n{report}")
            except Exception as e:  # noqa: BLE001 - optional specialist; logged, review continues
                _specialist_failed(failures, role, e)
        notes = "\n\n".join(reports)
        if notes:
            self.specialist_review_path.write_text(notes, encoding="utf-8")
        return notes

    def ensure_visual_review_specialist(self) -> None:
        if self.state.get("visual_image_paths") and not any(
            item.get("role") == "uiux_visual_review"
            for item in self.state.get("specialists", [])
        ):
            self.state.setdefault("specialists", []).append(
                {"role": "uiux_visual_review", "reason": "Visual inputs provided"}
            )

    # State Machine Delegation to Role Agents
    def step_planning(self):
        return self.manager.step_planning()

    def step_developing_plan(self):
        return self.developer.step_developing_plan()

    def step_reviewing_plan(self):
        return self.architect.step_reviewing_plan()

    def step_implementing(self):
        return self.developer.step_implementing()

    def step_testing(self):
        return self.qa.step_testing()

    def step_reviewing_code(self):
        return self.reviewer.step_reviewing_code()

    def step_completed(self):
        return self.manager.step_completed()

    def step_waiting_for_delivery(self):
        return self.manager.step_waiting_for_delivery()

    def step_researching(self):
        log_header("RESEARCHING (Sales / RA)")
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
        log_success(f"Research report saved to {self.human_report_path}")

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

    # State Dispatching
    def _require_known_state(self) -> None:
        from orchestrator.core.status import STAGE_LABELS

        current = self.state.get("state")
        if current not in STAGE_LABELS:
            raise RuntimeError(
                f"Unknown workflow state {current!r}; inspect {self.state_path} "
                "or use reset to start over."
            )

    def _step_unlocked(self):
        self.load_config_and_state()
        if self.check_pause_at_step_boundary():
            return False
        current_state = self.state["state"]
        log_info(f"Current state is: {current_state}")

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
            log_warning(f"Currently waiting for owner review. Next actions: {choices}")
        elif current_state == "FAILED":
            log_error("Workflow failed. Please reset or start a new task.")
        else:
            self._require_known_state()
        return True

    def step(self):
        with self.execution_lock():
            try:
                return self._step_unlocked()
            except ModelCallCancelled:
                self.check_pause_at_step_boundary()
                return False
            except LocalReviewRefused as error:
                current = self.state.get("state", "PLANNING")
                log_warning(str(error))
                self.pause_for_human_review(
                    "Orchestrator", str(error), current, current
                )
                return False

    def _reload_after_step(self) -> bool:
        """Reload after a finished step; never let a reload failure escape the run loop."""
        try:
            self.load_config_and_state()
            return True
        except Exception as error:  # noqa: BLE001 - surfaced as a human-review pause or logged
            current = self.state.get("state", "PLANNING")
            if current in {"COMPLETED", "WAITING_FOR_OWNER", "FAILED"}:
                # The step already stopped the run; keep its own record.
                log_error(f"Could not reload workflow state: {describe_error(error)}")
                return False
            self.pause_for_human_review(
                "Orchestrator", describe_error(error), current, current
            )
            return False

    def run_to_end(self):
        from orchestrator.core import memory_retro

        self.load_config_and_state()
        self._require_known_state()
        memory_retro.drain_if_due(self)
        delivery = self.state.get("delivery", {})
        if self.state.get("state") == "COMPLETED" and delivery.get("delivered"):
            log_success("Project already delivered; nothing to continue.")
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
                        describe_error(error),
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
                    "Orchestrator", describe_error(error), failed_state, failed_state
                )
                return
            if not self._reload_after_step():
                return
        if self.state["state"] == "COMPLETED":
            self._finish_completed()

    def _finish_completed(self):
        if self.consume_pause_request():
            return
        try:
            self.step()
        except DeliveryRepairQueued:
            raise
        except Exception as error:  # noqa: BLE001 - re-raised for CLI/GUI with retry hint
            raise RuntimeError(
                f"Could not finish the completed run: {describe_error(error)}. "
                "Fix the cause, then use `run` to retry."
            ) from error
