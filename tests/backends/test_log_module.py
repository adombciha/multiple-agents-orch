"""Contracts for the shared orchestrator terminal logging module."""

import ast
from unittest.mock import Mock

import pytest

from tests.helpers.paths import REPO_ROOT

NAMES = (
    "Colors",
    "log_info",
    "log_success",
    "log_warning",
    "log_error",
    "log_header",
    "describe_error",
)


@pytest.mark.parametrize(
    ("func_name", "expected"),
    [
        ("log_info", "\033[94m[*] m\033[0m\n"),
        ("log_success", "\033[92m[+] m\033[0m\n"),
        ("log_warning", "\033[93m[!] m\033[0m\n"),
        ("log_error", "\033[91m[-] m\033[0m\n"),
        ("log_header", "\n\033[95m\033[1m=== m ===\033[0m\n"),
    ],
)
def test_log_functions_print_the_exact_prefix_and_colour(
    capsys, func_name: str, expected: str
) -> None:
    from orchestrator.core import log

    getattr(log, func_name)("m")
    assert capsys.readouterr().out == expected


def test_describe_error_keeps_the_type_name() -> None:
    from orchestrator.core import log

    assert log.describe_error(RuntimeError("x")) == "RuntimeError: x"
    assert log.describe_error(RuntimeError()) == "RuntimeError"
    assert log.describe_error(KeyError("x")) == "KeyError: 'x'"


def test_log_module_imports_nothing_from_the_project() -> None:
    log_path = REPO_ROOT / "orchestrator" / "core" / "log.py"
    tree = ast.parse(log_path.read_text(encoding="utf-8"))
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
    assert not bad_imports, f"log.py imports project modules: {bad_imports}"


def test_state_no_longer_has_the_moved_names() -> None:
    from orchestrator.core import state

    for name in NAMES:
        assert not hasattr(state, name), f"orchestrator.core.state still defines {name}"


def test_no_file_takes_the_log_names_from_state() -> None:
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
    patch_targets = {f"orchestrator.core.state.{name}" for name in NAMES}
    offenders: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                is_state_import = node.module == "orchestrator.core.state" or (
                    node.level > 0 and node.module in ("state", "core.state")
                )
                if not is_state_import:
                    continue
                matched = [alias.name for alias in node.names if alias.name in name_set]
                if matched:
                    offenders.append(f"{rel}:{node.lineno}: {', '.join(matched)}")
            elif isinstance(node, ast.Constant) and node.value in patch_targets:
                offenders.append(f"{rel}:{node.lineno}: {node.value!r}")

    assert (
        not offenders
    ), "Files still take log names from orchestrator.core.state:\n" + "\n".join(
        offenders
    )


def test_patching_core_log_reaches_state_and_lazy_importers(
    initialized_orchestrator, monkeypatch
) -> None:
    from orchestrator.backends import ollama_client
    from orchestrator.core import workflow_control

    captured: list[str] = []
    monkeypatch.setattr("orchestrator.core.log.log_warning", captured.append)

    workflow_control._specialist_failed(None, "ra", RuntimeError("boom"))
    assert captured == ["Optional ra specialist failed: boom"]

    app = initialized_orchestrator
    app.config["role_model_backends"]["qa_middle"] = "ollama"
    app.config["role_model_tiers"]["qa_middle"] = ["x:1"]
    app.config["model_tiers"]["ollama"] = []
    monkeypatch.setattr(
        ollama_client, "discover_ollama_chat_models", Mock(return_value={"a:1": {}})
    )

    assert ollama_client.ollama_auto_candidates(app, "qa_middle") == []
    assert any("x:1" in text for text in captured[1:])
