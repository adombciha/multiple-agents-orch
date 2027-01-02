"""Subprocess execution, Git worktree isolation, reset backup, and merge cleanup."""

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
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from orchestrator.core import log

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def get_windows_host_ip(self: AgentOrchestrator) -> str:
    """Finds the default route gateway (usually the Windows Host IP in WSL)."""
    from orchestrator.backends.ollama_endpoint import get_windows_host_ip

    return get_windows_host_ip() or "127.0.0.1"


def agent_workspace(self: AgentOrchestrator) -> Path:
    """Return the workspace where agent commands are allowed to edit."""
    worktree = self.ai_dir / "worktree"
    if self.config.get("use_worktree", True) and worktree.exists():
        return worktree
    return self.workspace


def run_command(
    self: AgentOrchestrator,
    cmd: list[str],
    timeout: int = 1800,
    capture: bool = True,
    cwd: Path | None = None,
    progress_path: Path | None = None,
    env: dict[str, str] | None = None,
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
                partial = progress_path.read_text(encoding="utf-8", errors="replace")
        return -1, f"Timeout expired: {e}\n{partial}".rstrip()
    except Exception as e:  # noqa: BLE001 - failure is returned to the caller as command output
        return -1, f"Error running command: {e}"


def _terminate_progress_process(process: subprocess.Popen[str]) -> None:
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.poll() is None:
        process.kill()
    process.wait(timeout=5)
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            stream.close()


def _run_command_with_progress(
    self: AgentOrchestrator,
    cmd: list[str],
    cwd: Path,
    timeout: int,
    progress_path: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Publish test output without writing workflow state or acquiring another lock."""
    started = time.monotonic()
    self._test_progress = {
        "started": started,
        "timeout": timeout,
        "output_tail": "",
    }
    process = None
    seen = [0, 0]
    last_notice: float = -5.0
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
                        chunks.append(data[-1500:].decode("utf-8", errors="replace"))
                recent = "\n".join(chunk for chunk in chunks if chunk).strip()[-1500:]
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
                    log.log_info(
                        f"Test still running ({int(elapsed)}s / {timeout}s): {latest}"
                    )
                    last_notice = elapsed
                if elapsed >= timeout:
                    raise
    finally:
        if process is not None:
            _terminate_progress_process(process)
        self._test_progress = None


def setup_worktree(self: AgentOrchestrator) -> None:
    """Creates an isolated git worktree for development and QA testing."""
    if not self.config.get("use_worktree", True) or not self.has_git:
        return

    wt_path = self.ai_dir / "worktree"
    if not self.cleanup_worktree():
        raise RuntimeError("Git worktree cleanup failed; existing work was preserved.")

    log.log_info(
        f"Setting up isolated Git worktree at {wt_path} on branch 'ai-feature-branch'..."
    )
    wt_path.parent.mkdir(exist_ok=True, parents=True)

    code, output = self.run_command(
        ["git", "worktree", "add", "-b", "ai-feature-branch", str(wt_path)],
        cwd=self.workspace,
    )
    if code != 0:
        log.log_error(f"Failed to create git worktree: {output}")
        raise RuntimeError("Git worktree setup failed.")
    log.log_success("Git worktree successfully established.")


def _backup_reset_worktree(self: AgentOrchestrator, wt_path: Path) -> Path:
    """Keep committed history and all worktree files before an explicit discard."""
    archive_root = self.workspace / ".ai-company-archive"
    if archive_root.is_symlink():
        raise RuntimeError("Reset archive directory must not be a symlink.")
    archive_root.mkdir(exist_ok=True)
    head = self._checked_git_output(
        ["rev-parse", "refs/heads/ai-feature-branch"], self.workspace
    ).strip()

    def fingerprint() -> str:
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
                raise RuntimeError(f"Cannot safely back up special file: {relative}")
            values.append([str(relative), mode, hashlib.sha256(content).hexdigest()])
        return hashlib.sha256(
            json.dumps(values, ensure_ascii=False).encode()
        ).hexdigest()

    before = fingerprint()
    with tempfile.TemporaryDirectory(prefix=".reset-", dir=archive_root) as temporary:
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
        log.log_info(f"Reset backup preserved at {destination}")
    return destination


def cleanup_worktree(
    self: AgentOrchestrator, merge: bool = False, *, discard: bool = False
) -> bool:
    """Cleans up the git worktree, optionally merging the changes back first."""
    wt_path = self.ai_dir / "worktree"
    if discard and merge:
        raise ValueError("Discard is only available for explicit reset, not merge.")
    if wt_path.is_symlink() or not self.ai_dir.resolve().is_relative_to(
        self.workspace.resolve()
    ):
        log.log_error(
            "Worktree path is outside this project or is a symlink; preserved."
        )
        return False
    if merge:
        self.state.pop("worktree_failure_stage", None)
        self.state.pop("worktree_merge_error", None)
        self.state.pop("worktree_conflict_files", None)
    worktree_exists = wt_path.exists() or wt_path.is_symlink()
    if not self.config.get("use_worktree", True) or not self.has_git:
        if not worktree_exists:
            return True
        log.log_error(
            "Cannot safely clean an existing worktree while worktree mode or Git is unavailable."
        )
        return False

    code, listed = self.run_command(
        ["git", "worktree", "list", "--porcelain"], cwd=self.workspace
    )
    if code != 0:
        log.log_error(f"Failed to list Git worktrees: {listed}")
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
        if code != 0:
            log.log_error("The owned worktree branch no longer exists.")
            return False
        else:
            log.log_info(f"Merging 'ai-feature-branch' back into {self.base_branch}...")
            code, status = self.run_command(
                ["git", "status", "--porcelain"], cwd=wt_path
            )
            if code != 0:
                log.log_error(f"Failed to inspect feature worktree: {status}")
                return False
            changes = status.partition("stdout:\n")[2].partition("\nstderr:")[0].strip()
            if changes:
                code, output = self.run_command(["git", "add", "."], cwd=wt_path)
                if code != 0:
                    log.log_error(f"Failed to stage feature worktree: {output}")
                    self.state["worktree_failure_stage"] = "stage"
                    self.state["worktree_merge_error"] = output
                    return False
                code, output = self.run_command(
                    ["git", "commit", "-m", "AI Auto-commit before merge"],
                    cwd=wt_path,
                )
                if code != 0:
                    log.log_error(f"Failed to commit feature worktree: {output}")
                    self.state["worktree_failure_stage"] = "commit"
                    self.state["worktree_merge_error"] = output
                    return False

            code, output = self.run_command(
                ["git", "merge", "ai-feature-branch"], cwd=self.workspace
            )
            if code != 0:
                log.log_error(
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
                log.log_warning(
                    "Merge was aborted; the preserved feature worktree will be repaired by RD."
                )
                log.log_warning(
                    "The 'ai-feature-branch' and your worktree are preserved."
                )
                return False
            log.log_success(f"Successfully merged changes to {self.base_branch}!")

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
                raise RuntimeError("Worktree ownership changed; nothing was removed.")
        except (OSError, RuntimeError, tarfile.TarError) as error:
            log.log_error(f"Reset backup failed; worktree preserved: {error}")
            return False
    log.log_info("Removing Git worktree...")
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
        log.log_error(f"Failed to remove git worktree: {output}")
        return False
    if discard:
        expected_head = json.loads((backup / "manifest.json").read_text())["head"]
        if (
            self._checked_git_output(
                ["rev-parse", "refs/heads/ai-feature-branch"], self.workspace
            ).strip()
            != expected_head
        ):
            log.log_error(
                "Feature branch moved during reset; branch preserved with reset backup."
            )
            return False
    code, output = self.run_command(
        ["git", "branch", "-D" if discard else "-d", "ai-feature-branch"],
        cwd=self.workspace,
    )
    if code != 0:
        log.log_error(f"Failed to delete feature branch: {output}")
        return False
    return True


def revision_task_id(
    self: AgentOrchestrator, prefix: str, start: int | None = None
) -> str:
    """Return f"{prefix}-{code_revisions}" (or `start` when given), or the next
    free number, so a new revision task never reuses an earlier task's id or
    its per-task counters."""
    from orchestrator.core.state import PER_TASK_STATE_KEYS

    used = {str(task.get("id", "")) for task in self.state.get("tasks", [])}
    state_map = cast(dict[str, Any], self.state)
    for key in PER_TASK_STATE_KEYS:
        used.update(str(k) for k in (state_map.get(key) or {}))
    number = int(self.state.get("code_revisions", 0)) if start is None else start
    while any(
        i == f"{prefix}-{number}" or i.startswith(f"{prefix}-{number}-") for i in used
    ):
        number += 1
    return f"{prefix}-{number}"


def queue_worktree_repair_task(self: AgentOrchestrator) -> dict[str, Any]:
    """Queues a scoped RD task for a failed final worktree merge."""
    tasks = self.state.setdefault("tasks", [])
    conflict_files = self.state.pop("worktree_conflict_files", [])
    error = self.state.pop("worktree_merge_error", "Unknown Git merge failure.")
    task = self.build_fix_task(
        "FIX-MERGE",
        f"Resolve the Git worktree merge failure before final cleanup:\n{error[:2000]}",
        conflict_files,
        start_index=1,
    )
    tasks.append(task)
    self.state["state"] = "IMPLEMENTING"
    self.save_state()
    with open(self.action_items_path, "w", encoding="utf-8") as f:
        json.dump(tasks, f, indent=2)
    return task
