"""Implementation approval gates and pre-existing workspace change acceptance."""

from __future__ import annotations

import hashlib
import os
import time
import uuid
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.core.errors import ImplementationApprovalError
from orchestrator.delivery import acceptance, delivery
from orchestrator.delivery.delivery_preview import delivery_snapshot_id

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def implementation_approval_evidence(self: AgentOrchestrator) -> dict[str, Any]:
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
        and record.get("acceptance_criteria", []) == acceptance.plan_rows(self.state)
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
                "baseline_fingerprint": previous.get("baseline", {}).get("fingerprint"),
                "implementation_started": bool(previous.get("implementation_start")),
                "started_at": previous.get("implementation_start", {}).get(
                    "started_at"
                ),
            }
            for previous in history[-3:]
        ],
        "approval_history_count": len(history),
    }


def implementation_file_scope(self: AgentOrchestrator) -> list[str]:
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


def writable_implementation_file_scope(self: AgentOrchestrator) -> list[str]:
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


def revoke_implementation_approval(self: AgentOrchestrator) -> None:
    record = self.state.pop("implementation_approval", None)
    if record:
        self.state.setdefault("implementation_approval_history", []).append(record)


def record_implementation_approval(self: AgentOrchestrator, decision: str) -> None:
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


def prepare_implementation(self: AgentOrchestrator) -> dict[str, Any]:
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
        if record["baseline"] != self.existing_changes_snapshot(include_baseline=True):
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


def owner_acceptance_required(state: Mapping[str, Any]) -> bool:
    from orchestrator.core.status import owner_review_kind

    return owner_review_kind(state) == "accept_existing"


def _orchestrator_owned(self: AgentOrchestrator, cwd: Path, relative: str) -> bool:
    """Files the orchestrator writes in the workspace (run dir, company memory), not user changes."""
    from orchestrator.memory.brain import _db_path
    from orchestrator.memory.training_log import TRAINING_DB_NAME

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


def _run_written_paths(self: AgentOrchestrator) -> set[str]:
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


def existing_changes_snapshot(
    self: AgentOrchestrator, *, include_baseline: bool = False
) -> dict[str, Any]:
    """Bind task files and, in Git workspaces, all tracked and untracked changes."""
    cwd = self.agent_workspace()
    if cwd.is_symlink() or not cwd.resolve().is_relative_to(self.workspace.resolve()):
        raise RuntimeError("Acceptance workspace escapes the project or is a symlink.")
    paths = set(self.implementation_file_scope())
    changed_paths: set[str] = set()
    git: dict[str, Any] = {}
    if self.has_git:
        evidence = delivery.collect_diff_evidence(
            self, cwd, include_tracked=True, include_untracked=True
        )
        git = {
            "head": self._checked_git_output(["rev-parse", "HEAD"], cwd),
            "target": self._checked_git_output(
                ["rev-parse", self.base_branch], self.workspace
            ),
            "baseline": evidence["baseline"],
            "index": self._checked_git_output(["ls-files", "--stage", "-z"], cwd),
            "diff": self._checked_git_output(
                ["diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD"], cwd
            ),
        }
        changed_paths.update(evidence["tracked_paths"])
        changed_paths.update(evidence["untracked_paths"])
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
        snapshot: dict[str, Any] = {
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


def present_existing_changes(self: AgentOrchestrator) -> dict[str, Any]:
    if not self.owner_acceptance_required(self.state):
        raise RuntimeError(
            "This workflow is not waiting for acceptance of existing changes."
        )
    preview: dict[str, Any] = {
        "snapshot": self.existing_changes_snapshot(),
        "review_reason": self.state.get("human_review_details", ""),
    }
    preview["id"] = delivery_snapshot_id(preview)
    self.state["owner_acceptance_preview"] = preview
    self.save_state()
    return preview


def accept_existing_changes(self: AgentOrchestrator, snapshot_id: str) -> None:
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


def existing_changes_acceptance_evidence(self: AgentOrchestrator) -> dict[str, Any]:
    record = self.state.get("existing_changes_acceptance", {})
    return {
        "record": record,
        "matches_current_changes": bool(record)
        and record.get("decision") == "accept_existing_changes"
        and record.get("snapshot") == self.existing_changes_snapshot(),
    }
