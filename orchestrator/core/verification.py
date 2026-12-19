"""The facts behind a delivery: the recorded test run and the reviewed files."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable
from pathlib import Path

from orchestrator.core import junit_report


def _file_hashes(app, paths: Iterable[str]) -> dict[str, str | None]:
    workspace = app.agent_workspace()
    return {
        path: (
            hashlib.sha256((workspace / path).read_bytes()).hexdigest()
            if (workspace / path).is_file()
            else None
        )
        for path in paths
    }


def record_run(
    app,
    command: str,
    code: int,
    output: str,
    target_files: list[str],
    docs_only: bool,
) -> None:
    """Write test_results.txt and keep the program's own record of the run."""
    from orchestrator.core.state import log_info

    with open(app.test_results_path, "w", encoding="utf-8") as f:
        f.write(f"Command: {command}\nExit Code: {code}\nOutput:\n{output}")
    app.state["test_run"] = {
        "command": command,
        "exit_code": code,
        "tests_executed": not docs_only,
        "junit": (
            None
            if docs_only
            else junit_report.outcome_counts(junit_report.xml_path(app))
        ),
        "files": _file_hashes(app, target_files),
    }
    log_info(f"Test exit code: {code}")


def test_run_summary(app) -> dict | None:
    """The recorded run, plus which target files differ from what was tested."""
    from orchestrator.core.state import delivery_snapshot_id

    record = app.state.get("test_run")
    if not record:
        return None
    files = record["files"]
    current = _file_hashes(app, files)
    return {
        "command": record["command"],
        "exit_code": record["exit_code"],
        "tests_executed": record["tests_executed"],
        "junit": record["junit"],
        "revision": delivery_snapshot_id(files),
        "changed_since_test": sorted(p for p in files if current[p] != files[p]),
    }


def render_test_run(app) -> str:
    """Markdown block the program appends to the final report."""
    heading = "## Test Run (recorded by the orchestrator)\n\n"
    run = test_run_summary(app)
    if run is None:
        return heading + "No test run was recorded for this run."
    if run["tests_executed"]:
        command = "\n".join(f"    {line}" for line in run["command"].splitlines())
        counts = run["junit"]
        shown = (
            ", ".join(f"{value} {name}" for name, value in counts.items())
            if counts
            else "not available"
        )
        lines = [
            f"Command:\n\n{command}\n",
            f"- Exit code: {run['exit_code']}",
            f"- JUnit counts (last pytest run in the command): {shown}",
        ]
    else:
        lines = [
            "No test command was run because every target is Markdown.\n",
            f"- Markdown check exit code: {run['exit_code']}",
        ]
    lines.append(f"- Tested revision: {run['revision']}")
    if run["changed_since_test"]:
        changed = ", ".join(run["changed_since_test"])
        lines.append(f"- Target files changed since the tests: {changed}")
    return heading + "\n".join(lines)


def _answered_by(verdict: dict) -> str:
    answered = "/".join(p for p in (verdict.get("backend"), verdict.get("model")) if p)
    if not answered:
        return "answering backend not recorded"
    route = verdict.get("configured_route") or ""
    text = f"answered by {answered} (configured route: {route})"
    if route.split("/", 1)[0] != verdict.get("backend"):
        text += ", not the configured backend"
    return text


def render_verdicts(app) -> str:
    """Markdown block naming each recorded verdict and who gave it."""
    heading = "## Verdicts (recorded by the orchestrator)\n\n"
    raw_reviews = app.state.get("review_verdicts")
    reviews = raw_reviews if isinstance(raw_reviews, dict) else {}
    lines = []
    for role, label in (("architect", "Architect"), ("reviewer", "Reviewer")):
        verdict = reviews.get(role)
        lines.append(
            f"- {label}: {verdict.get('status')}, {_answered_by(verdict)}"
            if isinstance(verdict, dict) and verdict
            else f"- {label}: no verdict recorded"
        )
    raw_qa = app.state.get("qa_verdicts")
    qa = [v for v in raw_qa if isinstance(v, dict)] if isinstance(raw_qa, list) else []
    if not qa:
        lines.append("- QA: no QA round was recorded")
    for v in qa:
        status = v.get("status") or "no valid verdict"
        lines.append(
            f"- QA {v.get('worker')} ({v.get('level')}): {status}, {_answered_by(v)}"
        )
    return heading + "\n".join(lines)


def render_recorded_evidence(app) -> str:
    """Test run and verdict blocks the program appends to the final report."""
    return render_test_run(app) + "\n\n" + render_verdicts(app)


def _git_entry(path: Path) -> str | None:
    """Git's view of a file: mode and content hash, or None when there is no file."""
    if path.is_symlink():
        return "120000:" + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    if not path.is_file():
        return None
    mode = "100755:" if path.stat().st_mode & 0o100 else "100644:"
    return mode + hashlib.sha256(path.read_bytes()).hexdigest()


def _changed_paths(app, baseline: str) -> set[str]:
    """Task files that differ from the baseline, including untracked ones."""
    workspace = app.agent_workspace()
    listings = (
        ["diff", "--name-only", "--no-renames", "-z", baseline],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    return {
        path
        for args in listings
        for path in app._checked_git_output(args, workspace).split("\0")
        if path and not app._orchestrator_owned(workspace, path)
    }


def reviewed_files(app, baseline: str) -> dict:
    """What the Reviewer is given: the baseline and every changed file's entry."""
    workspace = app.agent_workspace()
    return {
        "baseline": baseline,
        "files": {
            path: _git_entry(workspace / path) for path in _changed_paths(app, baseline)
        },
    }


def changed_since_review(app) -> list[str] | None:
    """Files that differ from what the Reviewer was given, or None without a record."""
    record = app.state.get("reviewed_files")
    if record is None:
        return None
    workspace = app.agent_workspace()
    files = record["files"]
    paths = set(files) | _changed_paths(app, record["baseline"])
    return sorted(
        path
        for path in paths
        # "not in" matters: a deleted, unreviewed file has the entry None.
        if path not in files or _git_entry(workspace / path) != files[path]
    )


class DirectWriteRejected(RuntimeError):
    """The Developer changed files itself; a plain RuntimeError so it is retried."""


def _guard_error(error: Exception):
    from orchestrator.core.state import ImplementationApprovalError

    return ImplementationApprovalError(
        f"Cannot check the workspace for direct Developer writes: {error}. "
        "Fix the problem, then run `continue`."
    )


def _workspace_changes(app, workspace: Path) -> set[str]:
    """Paths that differ from HEAD (tracked) or are untracked and not ignored."""
    listings = (
        ["diff", "--name-only", "--no-renames", "--relative", "-z", "HEAD"],
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    return {
        path
        for args in listings
        for path in app._checked_git_output(args, workspace).split("\0")
        if path and not app._orchestrator_owned(workspace, path)
    }


def _raw_entry(path: Path) -> tuple | None:
    """Exact content of a path: link target, or bytes plus permission bits."""
    if path.is_symlink():
        return ("link", os.readlink(path))
    if path.is_file():
        return ("file", path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
    return None


def direct_write_snapshot(app) -> dict | None:
    """The workspace right before a Developer call, or None outside Git."""
    if not app.has_git:
        return None
    try:
        workspace = app.agent_workspace()
        head = app._checked_git_output(["rev-parse", "HEAD"], workspace).strip()
        # ponytail: holds the bytes of already-dirty files in memory; spill to disk if huge dirty trees matter
        files = {
            path: _raw_entry(workspace / path)
            for path in _workspace_changes(app, workspace)
        }
        # git restore rewrites a file with the umask mode; remember the real one.
        modes = {
            path: stat.S_IMODE(os.lstat(workspace / path).st_mode)
            for path in app._checked_git_output(["ls-files", "-z"], workspace).split(
                "\0"
            )
            if path
            and (workspace / path).is_file()
            and not (workspace / path).is_symlink()
        }
    except (RuntimeError, OSError) as error:
        raise _guard_error(error) from error
    return {"workspace": workspace, "head": head, "files": files, "modes": modes}


def _restore(app, workspace: Path, path: str, snapshot: dict) -> None:
    files = snapshot["files"]
    target = workspace / path
    if not target.parent.resolve().is_relative_to(workspace.resolve()):
        raise OSError(f"{path} is outside the workspace")
    if path not in files:
        in_head = app.run_command(
            ["git", "cat-file", "-e", f"HEAD:./{path}"], cwd=workspace
        )[0]
        if in_head == 0:
            # --worktree only: the index stays as it was, eol and filters apply.
            app._checked_git_output(
                ["restore", "--source=HEAD", "--worktree", "--", path], workspace
            )
            if path in snapshot["modes"]:
                os.chmod(target, snapshot["modes"][path])
            return
    if target.is_symlink() or target.exists():
        target.unlink()
    entry = files.get(path)
    if entry is None:
        return
    if entry[0] == "link":
        os.symlink(entry[1], target)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(entry[1])
    os.chmod(target, entry[2])


def revert_direct_writes(app, snapshot: dict | None) -> list[str]:
    """Put back every path the call changed; returns those paths, sorted."""
    if snapshot is None:
        return []
    workspace, files = snapshot["workspace"], snapshot["files"]
    try:
        if (
            app._checked_git_output(["rev-parse", "HEAD"], workspace).strip()
            != snapshot["head"]
        ):
            raise RuntimeError(
                "HEAD moved during the Developer call; its writes cannot be told apart"
            )
        changed = sorted(
            path
            for path in files.keys() | _workspace_changes(app, workspace)
            if path not in files or _raw_entry(workspace / path) != files[path]
        )
        for path in changed:
            _restore(app, workspace, path, snapshot)
    except (RuntimeError, OSError) as error:
        raise _guard_error(error) from error
    return changed
