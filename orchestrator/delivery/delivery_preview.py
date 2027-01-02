"""Delivery snapshot capture, formatting check, presentation, and validation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from orchestrator.core import log
from orchestrator.core.errors import DeliveryRepairQueued
from orchestrator.delivery import acceptance, delivery, verification

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def delivery_snapshot_id(snapshot: Mapping[str, Any]) -> str:
    payload = json.dumps(
        snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


_DIFF_CHECK_FAILURE = re.compile(
    r"Git delivery check failed for (?:-c \S+ )?diff --check "
)


def _delivery_state_fingerprint(
    self: AgentOrchestrator, state: Mapping[str, Any] | None = None
) -> str:
    values: dict[str, Any] = dict(deepcopy(self.state if state is None else state))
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


def _git_stdout(output: str) -> str:
    if "stdout:\n" not in output:
        return output
    return output.partition("stdout:\n")[2].partition("\nstderr:")[0]


def _check_diff_whitespace(self: AgentOrchestrator, baseline: str, cwd: Path) -> None:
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


def _checked_git_output(self: AgentOrchestrator, args: list[str], cwd: Path) -> str:
    code, output = self.run_command(["git", *args], cwd=cwd)
    if code != 0:
        raise RuntimeError(
            f"Git delivery check failed for {' '.join(args)}: {output.strip()}"
        )
    return self._git_stdout(output)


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


def _delivery_baseline(self: AgentOrchestrator, cwd: Path) -> str:
    return self._checked_git_output(
        ["merge-base", "HEAD", self.base_branch], cwd
    ).strip()


def _delivery_workspace(self: AgentOrchestrator) -> Path:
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


def delivery_operation(self: AgentOrchestrator) -> str:
    if not self.has_git:
        return "confirm_without_merge"
    if self.config.get("use_worktree", True):
        return "merge"
    if (self.ai_dir / "worktree").exists() or (self.ai_dir / "worktree").is_symlink():
        raise RuntimeError(
            "An existing worktree cannot be ignored while worktree mode is disabled."
        )
    return "confirm_without_merge"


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
    self: AgentOrchestrator, cwd: Path, paths: list[str]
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


def _preview_state_fields(self: AgentOrchestrator) -> dict[str, Any]:
    return {
        "workflow_state": self.state.get("state"),
        "state_fingerprint": self._delivery_state_fingerprint(),
        "review_verdicts": deepcopy(self.state.get("review_verdicts", {})),
        "qa_verdicts": deepcopy(self.state.get("qa_verdicts")),
        "test_run": verification.test_run_summary(self),
        "changed_since_review": verification.changed_since_review(self),
    }


def _build_delivery_preview(
    self: AgentOrchestrator, operation: str = "merge"
) -> dict[str, Any]:
    operation = operation.strip()
    if not operation:
        raise ValueError("Delivery operation is required.")

    if not self.has_git:
        if (
            operation != "confirm_without_merge"
            or (self.ai_dir / "worktree").exists()
            or (self.ai_dir / "worktree").is_symlink()
        ):
            raise RuntimeError("An existing worktree cannot be delivered without Git.")
        preview = {
            "scheduled_operation": operation,
            "diff_stat": "No Git merge is scheduled.",
            "changelog_entry": delivery._changelog_entry(self),
            **self._preview_state_fields(),
        }
        revision, criteria = acceptance.preview_rows(self)
        if criteria:
            preview["acceptance"] = criteria
            preview["acceptance_revision"] = revision
        return preview

    source_cwd = self._delivery_workspace()
    source_commit = self._checked_git_output(["rev-parse", "HEAD"], source_cwd).strip()
    source_branch = self._checked_git_output(
        ["rev-parse", "--abbrev-ref", "HEAD"], source_cwd
    ).strip()
    target_commit = self._checked_git_output(
        ["rev-parse", self.base_branch], self.workspace
    ).strip()
    target_branch = self._checked_git_output(
        ["branch", "--show-current"], self.workspace
    ).strip()
    index_entries = self._checked_git_output(["ls-files", "--stage", "-z"], source_cwd)
    baseline = self._delivery_baseline(source_cwd)
    evidence = delivery.collect_diff_evidence(
        self,
        source_cwd,
        baseline=baseline,
        include_stat=True,
        include_tracked=True,
        include_untracked=True,
    )
    diff_stat = evidence["diff_stat"]
    git_status = self._checked_git_output(["status", "--short"], source_cwd)
    tracked_paths = evidence["tracked_paths"]
    untracked_paths = evidence["untracked_paths"]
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


def queue_delivery_content_repair(self: AgentOrchestrator, error: Exception) -> bool:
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
        task for task in tasks if str(task.get("id", "")).startswith("FIX-DELIVERY-")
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
        task = self.build_fix_task(
            "FIX-DELIVERY",
            "Fix only the reported Git content errors without changing behavior or historical entries. "
            "Preserve the original task scope; do not run Git merge, reset, or delivery confirmation.\n"
            + message,
            paths,
            contract_format="file_edits",
            task_id=f"FIX-DELIVERY-{len(repairs) + 1}",
        )
        tasks.append(task)
    self.state["state"] = "IMPLEMENTING"
    self.state["delivery_artifacts_prepared"] = False
    self.state.setdefault("delivery", {})["report_done"] = False
    state = cast(dict[str, Any], self.state)
    for key in (
        "delivery_preview",
        "delivery_preview_presented",
        "delivery_confirmed",
        "presented_delivery_snapshot",
    ):
        state.pop(key, None)
    self.save_state()
    self.action_items_path.write_text(
        json.dumps(tasks, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    log.log_warning(
        "Delivery content errors returned to RD; QA, review and a new delivery confirmation remain required."
    )
    return True


def get_delivery_preview(self: AgentOrchestrator) -> dict[str, Any]:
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


def create_delivery_preview(
    self: AgentOrchestrator, operation: str = "merge"
) -> dict[str, Any]:
    if self.state.get("delivery_preview") or self.state.get("delivery_confirmed"):
        state = cast(dict[str, Any], self.state)
        for key in (
            "delivery_preview",
            "delivery_confirmed",
            "delivery_preview_presented",
            "presented_delivery_snapshot",
        ):
            state.pop(key, None)
        self.save_state()
    if self.has_git:
        self.prepare_delivery_formatting()
    preview = self._build_delivery_preview(operation)
    self.state["delivery_preview"] = deepcopy(preview)
    self.state["delivery_preview_presented"] = False
    self.state["delivery_confirmed"] = False
    self.state.pop("presented_delivery_snapshot", None)
    self.save_state()
    return deepcopy(preview)


def prepare_delivery_formatting(self: AgentOrchestrator) -> None:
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

    run_format = cast(Callable[[Path, list[Path]], int], format_files)
    paths = self._checked_git_output(
        ["diff", "HEAD", "--name-only", "--diff-filter=ACMR", "-z"], cwd
    ).split("\0")
    paths += self._checked_git_output(
        ["ls-files", "--others", "--exclude-standard", "-z"], cwd
    ).split("\0")
    try:
        result = run_format(cwd, [Path(path) for path in sorted(set(paths)) if path])
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(f"Delivery formatting failed: {error}") from error
    if result:
        raise RuntimeError(
            "Delivery formatting failed; worktree preserved and index unchanged. Review formatter output before retrying delivery."
        )


def capture_delivery_preview(
    self: AgentOrchestrator, operation: str = "merge"
) -> dict[str, Any]:
    return self.create_delivery_preview(operation)


def present_delivery_preview(
    self: AgentOrchestrator, preview: dict[str, Any] | None = None
) -> dict[str, Any]:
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


def mark_delivery_preview_presented(
    self: AgentOrchestrator, preview: dict[str, Any] | None = None
) -> dict[str, Any]:
    return self.present_delivery_preview(preview)


def validate_delivery_preview(
    self: AgentOrchestrator,
    preview: dict[str, Any] | None = None,
    operation: str | None = None,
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
        raise RuntimeError("Delivery preview does not match the persisted snapshot.")
    if operation is not None and operation != stored.get("scheduled_operation"):
        raise RuntimeError("Scheduled delivery operation changed.")

    persisted_state: dict[str, Any] = (
        self.read_state_snapshot() if self.state_path.exists() else dict(self.state)
    )
    if self._delivery_state_fingerprint() != stored.get("state_fingerprint"):
        raise RuntimeError("Workflow state changed since delivery preview.")
    if self._delivery_state_fingerprint(persisted_state) != stored.get(
        "state_fingerprint"
    ):
        raise RuntimeError("Persisted workflow state changed since delivery preview.")

    current = self._build_delivery_preview(self.delivery_operation())
    expected = deepcopy(stored)
    if current != expected:
        raise RuntimeError("Git or acceptance evidence changed since delivery preview.")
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
    self: AgentOrchestrator,
    preview: dict[str, Any] | None = None,
    operation: str | None = None,
) -> bool:
    return self.validate_delivery_preview(preview, operation)


def confirm_delivery(
    self: AgentOrchestrator,
    preview: dict[str, Any] | None = None,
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


def _completed_run_needs_preservation(
    self: AgentOrchestrator, state: Mapping[str, Any]
) -> bool:
    return delivery.is_undelivered_completed(self, state)
