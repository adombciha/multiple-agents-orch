"""Contracts for the shared orchestrator exception module."""

import ast

from tests.helpers.paths import REPO_ROOT

NAMES = (
    "ModelCallCancelled",
    "ResponseContractError",
    "DeliveryRepairQueued",
    "DeveloperContractRetryExhausted",
    "DeveloperCallLimitReached",
    "ImplementationApprovalError",
    "LocalReviewRefused",
)


def test_errors_module_defines_every_exception_with_its_hierarchy():
    from orchestrator.core import errors

    for name in NAMES:
        cls = getattr(errors, name)
        assert cls.__module__ == "orchestrator.core.errors"

    assert issubclass(errors.ModelCallCancelled, BaseException)
    assert not issubclass(errors.ModelCallCancelled, Exception)
    assert issubclass(
        errors.DeveloperContractRetryExhausted, errors.ResponseContractError
    )
    for name in NAMES:
        if name in ("ModelCallCancelled", "DeveloperContractRetryExhausted"):
            continue
        assert issubclass(getattr(errors, name), RuntimeError)


def test_errors_module_imports_nothing_from_the_project():
    errors_path = REPO_ROOT / "orchestrator" / "core" / "errors.py"
    tree = ast.parse(errors_path.read_text(encoding="utf-8"))
    bad_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "orchestrator" or alias.name.startswith(
                    "orchestrator."
                ):
                    bad_imports.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if (
                node.level > 0
                or module == "orchestrator"
                or module.startswith("orchestrator.")
            ):
                dots = "." * node.level
                bad_imports.append(
                    f"line {node.lineno}: from {dots}{module} import ..."
                )
    assert not bad_imports, f"errors.py imports project modules: {bad_imports}"


def test_no_file_takes_the_exceptions_from_state():
    files = sorted(
        {
            *REPO_ROOT.glob("*.py"),
            *(REPO_ROOT / "orchestrator").rglob("*.py"),
            *(REPO_ROOT / "tests").rglob("*.py"),
        }
    )
    state_file = REPO_ROOT / "orchestrator" / "core" / "state.py"
    assert state_file in files, f"Expected {state_file} in scanned files"

    name_set = set(NAMES)
    offenders: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            is_state_import = node.module == "orchestrator.core.state" or (
                node.level > 0 and node.module in ("state", "core.state")
            )
            if not is_state_import:
                continue
            matched = [alias.name for alias in node.names if alias.name in name_set]
            if matched:
                offenders.append(f"{rel}:{node.lineno}: {', '.join(matched)}")

    assert (
        not offenders
    ), "Files still import exceptions from orchestrator.core.state:\n" + "\n".join(
        offenders
    )
