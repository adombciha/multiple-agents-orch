"""JUnit XML from QA's pytest run: where it goes and which node IDs failed."""

from __future__ import annotations

import shlex
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from pathlib import Path

CONFIG_FILES = (
    "pytest.ini",
    ".pytest.ini",
    "pytest.toml",
    ".pytest.toml",
    "pyproject.toml",
    "tox.ini",
    "setup.cfg",
)


def xml_path(orchestrator) -> Path:
    return orchestrator.ai_dir / "junit.xml"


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
) -> dict | None:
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


def outcome_counts(path: Path) -> dict[str, int] | None:
    """Testcases per outcome; None when there is no readable report."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for case in root.iter("testcase"):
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
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return None
    failed = {}
    for case in root.iter("testcase"):
        if case.find("failure") is not None or case.find("error") is not None:
            node_id, file = _node_id(case)
            failed.setdefault(node_id, file)
    return list(failed.items())
