"""The move to core/log must not break a late-bound name or change what users see."""

import ast
import importlib
from unittest.mock import Mock

from orchestrator.backends import vendor_quota
from tests.helpers.paths import REPO_ROOT

PACKAGE_FILES = sorted((REPO_ROOT / "orchestrator").rglob("*.py"))


def _project_imports():
    """Yield (tree, path, module, alias) for every `from orchestrator... import`."""
    for path in PACKAGE_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level:
                continue
            if (node.module or "").split(".")[0] != "orchestrator":
                continue
            for alias in node.names:
                yield tree, rel, node.module, alias


def _resolves(module: str, name: str) -> bool:
    """Whether `from module import name` would succeed."""
    if hasattr(importlib.import_module(module), name):
        return True
    try:
        importlib.import_module(f"{module}.{name}")
    except ModuleNotFoundError:
        return False
    return True


def test_every_project_import_resolves_including_function_local_ones() -> None:
    # A wrongly split import inside a function only fails when that function runs,
    # and ruff does not check that the source module has the name.
    broken = [
        f"{rel}: from {module} import {alias.name}"
        for _, rel, module, alias in _project_imports()
        if not _resolves(module, alias.name)
    ]
    assert not broken, f"Imports that would raise at runtime: {broken}"


def test_every_attribute_read_from_log_or_state_modules_exists() -> None:
    # Same blind spot for `log.log_sucess(...)` or a leftover `state.log_info(...)`.
    checked_modules = {"orchestrator.core.log", "orchestrator.core.state"}
    seen: set[str] = set()
    missing: list[str] = []
    for tree, rel, module, alias in _project_imports():
        target = f"{module}.{alias.name}"
        if target not in checked_modules:
            continue
        bound = alias.asname or alias.name
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == bound
            ):
                seen.add(target)
                if not hasattr(importlib.import_module(target), node.attr):
                    missing.append(f"{rel}:{node.lineno}: {bound}.{node.attr}")
    assert "orchestrator.core.log" in seen, "the scan found no log.<name> use"
    assert not missing, f"Attributes that do not exist: {missing}"


def test_package_still_exports_colors() -> None:
    import orchestrator
    from orchestrator.core import log

    assert orchestrator.Colors is log.Colors
    assert "Colors" in orchestrator.__all__


CLEAN = "stdout:\n\nstderr:\n"


def _worktree_app(app, monkeypatch, results: list[tuple[int, str]]) -> Mock:
    """Make `app` own a worktree; `results` answer the git calls after the listing."""
    app.has_git = True
    app.base_branch = "main"
    listing = (
        f"stdout:\nworktree {app.ai_dir / 'worktree'}\n"
        "branch refs/heads/ai-feature-branch\n\nstderr:\n"
    )
    run = Mock(side_effect=[(0, listing), *results])
    monkeypatch.setattr(app, "run_command", run)
    return run


def test_merge_with_missing_branch_stops_with_an_error(
    initialized_orchestrator, monkeypatch, capsys
) -> None:
    app = initialized_orchestrator
    run = _worktree_app(app, monkeypatch, [(1, "")])
    capsys.readouterr()

    assert app.cleanup_worktree(merge=True) is False

    assert capsys.readouterr().out == (
        "\033[91m[-] The owned worktree branch no longer exists.\033[0m\n"
    )
    assert run.call_count == 2  # nothing merged, removed or deleted


def test_merge_of_a_clean_worktree_reports_success_once_and_removes_it(
    initialized_orchestrator, monkeypatch, capsys
) -> None:
    app = initialized_orchestrator
    # show-ref, status, merge, worktree remove, branch delete
    results = [(0, ""), (0, CLEAN), (0, "merged"), (0, ""), (0, "")]
    run = _worktree_app(app, monkeypatch, results)

    assert app.cleanup_worktree(merge=True) is True

    out = capsys.readouterr().out
    assert out.count("[+] Successfully merged changes to main!") == 1
    assert run.call_args_list[-1].args[0][:3] == ["git", "branch", "-d"]


def test_merge_conflict_never_reports_success(
    initialized_orchestrator, monkeypatch, capsys
) -> None:
    app = initialized_orchestrator
    # show-ref, status, merge, conflicted files, merge --abort
    results = [(0, ""), (0, CLEAN), (1, "conflict"), (0, CLEAN), (0, "")]
    run = _worktree_app(app, monkeypatch, results)

    assert app.cleanup_worktree(merge=True) is False

    out = capsys.readouterr().out
    assert "Successfully merged" not in out
    assert "[!] Merge was aborted" in out
    assert run.call_args_list[-1].args[0] == ["git", "merge", "--abort"]


def test_failed_route_warning_still_names_backend_and_model(
    initialized_orchestrator, monkeypatch, capsys
) -> None:
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [
        ["codex", "auto"],
        ["agy", "auto:gemini-flash-medium"],
    ]
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    monkeypatch.setattr(app, "call_codex", Mock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(app, "call_agy", Mock(return_value="ok"))

    assert app.call_role_model_routes("manager", "plan this task") == "ok"

    assert (
        "\033[93m[!] codex/auto failed: down; trying next route.\033[0m\n"
        in capsys.readouterr().out
    )
