"""Contracts for the shared orchestrator exception module."""

import ast

import pytest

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


@pytest.mark.parametrize(
    ("name", "base"),
    [
        ("ModelCallCancelled", "BaseException"),
        ("ResponseContractError", "RuntimeError"),
        ("DeliveryRepairQueued", "RuntimeError"),
        ("DeveloperContractRetryExhausted", "ResponseContractError"),
        ("DeveloperCallLimitReached", "RuntimeError"),
        ("ImplementationApprovalError", "RuntimeError"),
        ("LocalReviewRefused", "RuntimeError"),
    ],
)
def test_move_keeps_each_exception_direct_base(name: str, base: str) -> None:
    # issubclass alone would miss e.g. DeliveryRepairQueued slipping under
    # ResponseContractError, whose `except` clauses would then swallow it.
    from orchestrator.core import errors

    cls = getattr(errors, name)
    assert cls.__name__ == name
    assert [parent.__name__ for parent in cls.__bases__] == [base]


def test_each_exception_has_one_definition_and_state_forwards_no_unused_one() -> None:
    from orchestrator.core import state

    defined = [
        (node.name, path.relative_to(REPO_ROOT).as_posix())
        for path in (REPO_ROOT / "orchestrator").rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ClassDef) and node.name in NAMES
    ]
    assert sorted(defined) == sorted(
        (name, "orchestrator/core/errors.py") for name in NAMES
    )
    # state.py never raises or catches this one, so having it would be a shim.
    assert not hasattr(state, "DeveloperContractRetryExhausted")


def _reads_through_state(source: str) -> list[int]:
    """Line numbers reaching a moved exception via the state module object."""
    tree = ast.parse(source)
    aliases = {"orchestrator.core.state"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "orchestrator.core":
            aliases.update(a.asname or a.name for a in node.names if a.name == "state")
        elif isinstance(node, ast.Import):
            aliases.update(
                a.asname
                for a in node.names
                if a.name == "orchestrator.core.state" and a.asname
            )

    patch_targets = {f"orchestrator.core.state.{name}" for name in NAMES}
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):  # state_mod.LocalReviewRefused
            if node.attr in NAMES and ast.unparse(node.value) in aliases:
                lines.append(node.lineno)
        elif isinstance(node, ast.Call) and len(node.args) >= 2:
            # monkeypatch.setattr / patch.object / getattr(state_mod, "Name")
            target, name = node.args[0], node.args[1]
            if (
                isinstance(name, ast.Constant)
                and name.value in NAMES
                and ast.unparse(target) in aliases
            ):
                lines.append(node.lineno)
        elif isinstance(node, ast.Constant) and node.value in patch_targets:
            lines.append(node.lineno)  # mock.patch("orchestrator.core.state.Name")
    return sorted(lines)


def test_state_access_detector_catches_every_form() -> None:
    source = "\n".join(
        [
            "from orchestrator.core import state as state_mod",
            "import orchestrator.core.state",
            "state_mod.LocalReviewRefused",
            "orchestrator.core.state.ModelCallCancelled",
            "patch.object(state_mod, 'ResponseContractError')",
            "patch('orchestrator.core.state.DeliveryRepairQueued')",
            "state_mod.log_warning",
        ]
    )
    assert _reads_through_state(source) == [3, 4, 5, 6]


def test_no_file_reaches_the_exceptions_through_the_state_module() -> None:
    # The `from ... import` scan above cannot see attribute access or patch
    # targets; those keep working by accident because state.py imports the names.
    paths = [
        *REPO_ROOT.glob("*.py"),
        *(REPO_ROOT / "orchestrator").rglob("*.py"),
        *(REPO_ROOT / "tests").rglob("*.py"),
    ]
    this_file = REPO_ROOT / "tests" / "backends" / "test_errors_module.py"
    offenders = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{line}"
        for path in paths
        if path != this_file  # holds the detector's own sample source
        for line in _reads_through_state(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, f"Reach the exceptions via core.errors: {offenders}"
