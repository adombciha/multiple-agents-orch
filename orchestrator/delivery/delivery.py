"""Unified delivery helpers: Git diff evidence, undelivered state check, completion, and merge-failure handling (#86, #78)."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


class DeliveryError(RuntimeError):
    pass


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise DeliveryError(f"Git check failed ({' '.join(args)}): {detail}")
    return result.stdout


def _workspace_changes(orchestrator: AgentOrchestrator) -> list[str]:
    output = _git(
        orchestrator.workspace,
        "status",
        "--porcelain",
        "--untracked-files=all",
    )
    try:
        ai_dir = orchestrator.ai_dir.relative_to(orchestrator.workspace).as_posix()
    except ValueError:
        ai_dir = ""
    changes = []
    for line in output.splitlines():
        path = line[3:].strip().strip('"')
        if (
            ai_dir and (path == ai_dir or path.startswith(f"{ai_dir}/"))
        ) or orchestrator._orchestrator_owned(orchestrator.workspace, path):
            continue
        changes.append(line)
    return changes


def _changelog_entry(orchestrator: AgentOrchestrator) -> str:
    run_id = orchestrator.state.get("run_id")
    if not run_id:
        return ""
    path = orchestrator.agent_workspace() / "CHANGELOG.md"
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    marker = f"<!-- ai-company-run: {run_id} -->"
    matched_line = next((line for line in content.splitlines() if marker in line), None)
    if matched_line is None:
        return ""
    entry = matched_line.replace(marker, "").strip()
    if entry:
        return entry
    start = content.find(marker)
    next_marker = content.find("<!-- ai-company-run:", start + len(marker))
    return content[start : next_marker if next_marker >= 0 else None].strip()


def _filter_untracked(
    orchestrator: AgentOrchestrator, cwd: Path, raw_paths: list[str]
) -> list[str]:
    internal = {orchestrator.ai_dir.name, orchestrator.execution_lock_path.name}
    return [
        path
        for path in raw_paths
        if path
        and path not in internal
        and not any(path.startswith(f"{name}/") for name in internal)
        and not orchestrator._orchestrator_owned(cwd, path)
    ]


def _collect_diff_paths(
    orchestrator: AgentOrchestrator,
    target_cwd: Path,
    resolved: str,
    include_tracked: bool,
    include_untracked: bool,
) -> dict[str, list[str]]:
    git_out = orchestrator._checked_git_output
    paths: dict[str, list[str]] = {}
    if include_tracked:
        raw_tracked = git_out(
            ["diff", "--name-only", "--no-renames", "-z", resolved], target_cwd
        )
        paths["tracked_paths"] = [p for p in raw_tracked.split("\0") if p]
    if include_untracked:
        raw = git_out(
            ["ls-files", "--others", "--exclude-standard", "-z"], target_cwd
        ).split("\0")
        paths["untracked_paths"] = _filter_untracked(orchestrator, target_cwd, raw)
    return paths


def collect_diff_evidence(
    orchestrator: AgentOrchestrator,
    cwd: Path | None = None,
    *,
    baseline: str | None = None,
    include_diff: bool = False,
    include_stat: bool = False,
    include_status: bool = False,
    status_paths: list[str] | None = None,
    include_tracked: bool = False,
    include_untracked: bool = False,
    include_untracked_diffs: bool = False,
    include_target_drift: bool = False,
) -> dict[str, Any]:
    """Single source of truth for Git diff, status and untracked file evidence (#86)."""
    target_cwd = orchestrator.agent_workspace() if cwd is None else cwd
    resolved = (
        baseline
        if baseline is not None
        else orchestrator._checked_git_output(
            ["merge-base", "HEAD", orchestrator.base_branch], target_cwd
        ).strip()
    )
    if not resolved:
        raise RuntimeError("Git returned an empty shared baseline")
    git_out = orchestrator._checked_git_output
    evidence: dict[str, Any] = {"baseline": resolved}
    if include_stat:
        evidence["diff_stat"] = git_out(["diff", "--stat", resolved], target_cwd)
    if include_diff:
        evidence["diff"] = git_out(["diff", resolved], target_cwd)
    if include_target_drift:
        evidence["target_drift"] = git_out(
            ["diff", "--stat", resolved, orchestrator.base_branch], target_cwd
        )
    if include_status or include_untracked_diffs:
        args = ["status", "--short", "--untracked-files=all"]
        if status_paths is not None:
            args.extend(["--", *status_paths])
        evidence["status"] = git_out(args, target_cwd)
    if include_untracked_diffs:
        evidence["untracked_diffs"] = orchestrator.reviewer._untracked_diffs(
            evidence["status"]
        )
    evidence.update(
        _collect_diff_paths(
            orchestrator, target_cwd, resolved, include_tracked, include_untracked
        )
    )
    return evidence


def is_undelivered_completed(
    orchestrator: AgentOrchestrator, state: Mapping[str, Any]
) -> bool:
    """Single check for whether a COMPLETED run still has undelivered work (#86)."""
    if state.get("state") != "COMPLETED":
        return False
    if state.get("workflow_mode") == "research":
        return False
    ai_dir = getattr(orchestrator, "ai_dir", None)
    if ai_dir is not None and (ai_dir / "worktree").exists():
        return True
    delivery_record = state.get("delivery")
    if isinstance(delivery_record, dict):
        return not delivery_record.get("delivered", False)
    return False


def mark_delivered(
    orchestrator: AgentOrchestrator, preview: Mapping[str, Any] | None = None
) -> None:
    """Single place that records delivery completion and clears preview flags (#86)."""
    record = orchestrator.state.setdefault("delivery", {})
    record["delivered"] = True
    record["report_done"] = True
    record["delivered_at"] = datetime.now(timezone.utc).isoformat()
    if isinstance(preview, Mapping) and preview.get("acceptance"):
        record["acceptance"] = preview["acceptance"]
    orchestrator.state["state"] = "COMPLETED"
    state = cast(dict[str, Any], orchestrator.state)
    for key in (
        "presented_delivery_snapshot",
        "delivery_preview",
        "delivery_preview_presented",
        "delivery_confirmed",
    ):
        state.pop(key, None)
    orchestrator.save_state()


def handle_merge_failure(orchestrator: AgentOrchestrator) -> None:
    """Single handler for worktree commit or merge failures during delivery (#86)."""
    from orchestrator.core.log import log_warning

    state = cast(dict[str, Any], orchestrator.state)
    for key in (
        "presented_delivery_snapshot",
        "delivery_preview",
        "delivery_preview_presented",
        "delivery_confirmed",
    ):
        state.pop(key, None)
    stage = orchestrator.state.get("worktree_failure_stage")
    error = orchestrator.state.get(
        "worktree_merge_error", "Git delivery failed before completion."
    )
    if stage == "merge" and orchestrator.state.get("worktree_conflict_files"):
        orchestrator.merge_failure_path.write_text(str(error), encoding="utf-8")
        log_warning(
            "Git merge conflict; preserving the worktree and queuing scoped repair."
        )
        orchestrator.queue_worktree_repair_task()
    elif (
        stage == "commit"
        and orchestrator._checked_git_output(
            ["diff", "--name-only"], orchestrator._delivery_workspace()
        ).strip()
    ):
        orchestrator.state["state"] = "WAITING_FOR_DELIVERY"
        orchestrator.create_delivery_preview(orchestrator.delivery_operation())
        log_warning(
            "Commit hook changed files. Review the refreshed Git impact and confirm again; no RD repair was queued."
        )
    else:
        orchestrator.pause_for_human_review(
            "Orchestrator",
            f"Git delivery failed at {stage or 'setup/cleanup'}; worktree preserved.\n{error}",
            "WAITING_FOR_DELIVERY",
            "WAITING_FOR_DELIVERY",
        )
