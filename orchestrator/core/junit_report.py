"""JUnit XML from QA's pytest run: where it goes and which node IDs failed."""

from __future__ import annotations

import glob
import shlex
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from pathlib import Path
from typing import Any

CONFIG_FILES = (
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)


def xml_path(orchestrator: Any) -> Path:
    return Path(orchestrator.ai_dir) / "junit.xml"


def _mentions_junit(text: str) -> bool:
    lowered = text.lower()
    return "junitxml" in lowered or "junit-xml" in lowered


def _read_config(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # absent or unreadable: it does not mention junit
        return ""


def pytest_env(
    worktree: Path, test_command: str, environ: Mapping[str, str], xml: Path
) -> dict[str, str] | None:
    """Env that makes pytest write xml, or None when the project already configures it."""
    if "pytest" not in test_command:
        return None
    addopts = environ.get("PYTEST_ADDOPTS", "")
    # ponytail: whole-file text search; a false positive only records "missing".
    if (
        _mentions_junit(test_command)
        or _mentions_junit(addopts)
        or any(_mentions_junit(_read_config(worktree / name)) for name in CONFIG_FILES)
    ):
        return None
    # pytest shlex-splits PYTEST_ADDOPTS, and the path may contain spaces.
    extra = [shlex.quote(f"--junitxml={xml}"), "-o", "junit_family=xunit1"]
    return {"PYTEST_ADDOPTS": " ".join(filter(None, [addopts.strip(), *extra]))}


def _node_id(case: ET.Element) -> tuple[str, str]:
    file = case.get("file", "")
    classname = case.get("classname", "")
    name = case.get("name", "")
    if not file:  # collection error
        return name or classname, ""
    module = file.removesuffix(".py").replace("\\", "/").replace("/", ".")
    if not classname and name == module:  # collection error: pytest's ID is the file
        return file, file
    classes = []
    if classname.startswith(f"{module}."):
        classes = classname.removeprefix(f"{module}.").split(".")
    return "::".join([file, *classes, name]), file


def read_cases(path: Path) -> list[ET.Element] | None:
    """Every testcase in the report; None when there is no readable report."""
    try:
        return list(ET.parse(path).getroot().iter("testcase"))
    except (OSError, ET.ParseError):
        return None


def outcome_counts(path: Path) -> dict[str, int] | None:
    """Testcases per outcome; None when there is no readable report."""
    cases = read_cases(path)
    if cases is None:
        return None
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for case in cases:
        if case.find("error") is not None:
            counts["errors"] += 1
        elif case.find("failure") is not None:
            counts["failed"] += 1
        elif case.find("skipped") is not None:
            counts["skipped"] += 1
        else:
            counts["passed"] += 1
    return counts


def failed_node_ids(path: Path) -> list[tuple[str, str]] | None:
    """(node_id, test_file) per failed test; None when there is no readable report."""
    cases = read_cases(path)
    if cases is None:
        return None
    failed: dict[str, str] = {}
    for case in cases:
        if case.find("failure") is not None or case.find("error") is not None:
            node_id, file = _node_id(case)
            failed.setdefault(node_id, file)
    return list(failed.items())


def passed_node_ids(path: Path) -> list[tuple[str, str]] | None:
    """(node_id, test_file) per passed test; None when there is no readable report."""
    cases = read_cases(path)
    if cases is None:
        return None
    not_passed: set[str] = set()
    passed: dict[str, str] = {}
    for case in cases:
        node_id, file = _node_id(case)
        if (
            case.find("failure") is not None
            or case.find("error") is not None
            or case.find("skipped") is not None
        ):
            not_passed.add(node_id)
            passed.pop(node_id, None)
        elif node_id not in not_passed:
            passed.setdefault(node_id, file)
    return list(passed.items())


def _is_ambiguous(workspace: Path, relative: Path) -> bool:
    """Whether several workspace files end with this path."""
    parts = relative.parts
    # ponytail: walks the whole workspace, only for an ID that matched.
    files = workspace.rglob(glob.escape(relative.name))
    same = (file for file in files if file.parts[-len(parts) :] == parts)
    next(same, None)
    return next(same, None) is not None


def _classnames(
    workspace: Path,
    path: str,
    classes: list[str],
    reported: set[str],
    printed_pass: bool,
) -> set[str]:
    """The reported classnames that name this workspace file, whatever the rootdir."""
    target = workspace / path
    names = set()
    for root in target.parents:
        relative = target.relative_to(root)
        module = relative.as_posix().removesuffix(".py").replace("/", ".")
        name = ".".join([module, *classes])
        if name not in reported:
            continue
        # The report ID may name another file with the same ending, unless it is the
        # whole criterion ID and the output has a PASSED line for exactly that.
        exact = root == workspace and printed_pass
        if not exact and _is_ambiguous(workspace, relative):
            continue
        names.add(name)
    return names


def case_outcome(
    cases: list[ET.Element], workspace: Path, node_id: str, printed_pass: bool
) -> tuple[str, str] | None:
    """(status, message) of node_id in the report; None when it has no such test."""
    # Parameters may hold "::", "/" or spaces, so cut them off before splitting.
    path, _, rest = node_id.partition("::")
    rest, bracket, params = rest.partition("[")
    *classes, name = rest.split("::")
    named = [case for case in cases if case.get("name") == name + bracket + params]
    workspace = workspace.absolute()
    if (workspace / path).is_file():
        reported = {case.get("classname", "") for case in named}
        classnames = _classnames(workspace, path, classes, reported, printed_pass)
        found = [case for case in named if case.get("classname") in classnames]
    elif printed_pass:
        # The ID is relative to a subdirectory the command changed into. Require
        # its PASSED line too: otherwise a criterion for a missing file would
        # pass through a same-named test elsewhere.
        tail = ".".join(["", path.removesuffix(".py").replace("/", "."), *classes])
        found = [c for c in named if f".{c.get('classname', '')}".endswith(tail)]
    else:
        found = []
    if not found:
        return None
    for case in found:
        for tag in ("failure", "error"):
            problem = case.find(tag)
            if problem is not None:  # an Element without children is falsy
                return "failed", problem.get("message", "")
    if any(case.find("skipped") is not None for case in found):
        return "skipped", ""
    return "passed", ""
