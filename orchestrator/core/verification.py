"""The facts behind a delivery: the recorded test run and the reviewed files."""

from __future__ import annotations

import hashlib
import os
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
