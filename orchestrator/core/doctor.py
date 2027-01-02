"""Read-only environment check for backend CLIs and configured Ollama models."""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import requests

from orchestrator.backends import ollama_client, ollama_endpoint
from orchestrator.core.config import (
    DEFAULT_CONFIG,
    merge_defaults,
    migrate_legacy_config,
)

GUARD_PLUGIN = "multi-agents-guard"
GUARD_SOURCE = Path(__file__).resolve().parents[2] / "plugins" / GUARD_PLUGIN


def installed_guard_dir() -> Path:
    """Return where `agy plugin install` installs the guard plugin."""
    return Path.home() / ".gemini" / "config" / "plugins" / GUARD_PLUGIN


def agy_guard_findings(config: Mapping[str, Any]) -> list[str]:
    """Warn when agy roles are configured, agy is on PATH, and the guard plugin is absent."""
    roles = backend_roles(config).get("agy")
    if not roles or shutil.which("agy") is None:
        return []
    installed_dir = installed_guard_dir()
    if (installed_dir / "hooks.json").is_file():
        return []
    prefix = (
        f"`agy` is used by: {', '.join(roles)}, but the {GUARD_PLUGIN} agy plugin "
        f"is not installed ({installed_dir}), so those agy calls can run commands "
        f"and write files their task policy forbids"
    )
    if (GUARD_SOURCE / "hooks.json").is_file():
        return [f"{prefix}. Install it with `agy plugin install {GUARD_SOURCE}`."]
    return [
        f"{prefix}, and this checkout has no plugins/{GUARD_PLUGIN} to install it from."
    ]


def load_config(config_path: Path | str) -> dict[str, Any]:
    """Read and migrate config.json in memory without writing anything."""
    loaded = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("config.json must contain a JSON object")
    return merge_defaults(DEFAULT_CONFIG, migrate_legacy_config(loaded))


def _iter_routes(config: Mapping[str, Any]) -> Iterator[tuple[str, Any, Any]]:
    role_routes = config.get("role_model_routes")
    if not isinstance(role_routes, dict):
        return
    for role, routes in role_routes.items():
        if not isinstance(role, str) or not isinstance(routes, (list, tuple)):
            continue
        for entry in routes:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                yield role, entry[0], entry[1]


def configured_ollama_models(config: Mapping[str, Any]) -> set[str]:
    """Pinned Ollama model names referenced anywhere in config."""
    raw: list[object] = []
    tiers_map = config.get("model_tiers")
    if isinstance(tiers_map, dict) and isinstance(
        tiers_map.get("ollama"), (list, tuple)
    ):
        raw.extend(tiers_map["ollama"])
    role_backends = config.get("role_model_backends")
    role_tiers = config.get("role_model_tiers")
    role_models = config.get("role_models")
    if isinstance(role_backends, dict):
        for role, backend in role_backends.items():
            if backend != "ollama":
                continue
            if isinstance(role_tiers, dict) and isinstance(
                role_tiers.get(role), (list, tuple)
            ):
                raw.extend(role_tiers[role])
            if isinstance(role_models, dict):
                raw.append(role_models.get(role))
    raw.extend(
        model for _, backend, model in _iter_routes(config) if backend == "ollama"
    )
    if (
        config.get("ollama_router_enabled", True)
        and config.get("router_backend", "ollama") == "ollama"
    ):
        raw.append(config.get("ollama_router_model", "d3:4b"))
    return set(ollama_client._pinned_model_names(raw))


def backend_roles(config: Mapping[str, Any]) -> dict[str, list[str]]:
    """Non-Ollama backends mapped to the sorted roles that reference them."""
    roles_by_backend: dict[str, set[str]] = {}
    for role, backend, _ in _iter_routes(config):
        if isinstance(backend, str) and backend and backend != "ollama":
            roles_by_backend.setdefault(backend, set()).add(role)
    backends_map = config.get("backends")
    if isinstance(backends_map, dict):
        for role, backend in backends_map.items():
            if (
                isinstance(role, str)
                and isinstance(backend, str)
                and backend
                and backend != "ollama"
            ):
                roles_by_backend.setdefault(backend, set()).add(role)
    return {
        backend: sorted(roles) for backend, roles in sorted(roles_by_backend.items())
    }


def installed_ollama_models(config: Mapping[str, Any]) -> tuple[set[str] | None, str]:
    """Query Ollama /api/tags without calling a model; return (models, reason)."""
    probe = SimpleNamespace(config=config)
    response = None
    try:
        base = ollama_endpoint.resolve(probe)
        response = ollama_endpoint.request(
            probe,
            requests.get,
            f"{base}/api/tags",
            timeout=config.get("ollama_router_timeout", 10),
        )
        if response.status_code != 200:
            return None, f"cannot read /api/tags (HTTP {response.status_code})"
        try:
            data = response.json()
        except ValueError:
            return None, "cannot read /api/tags (invalid JSON)"
    except requests.RequestException as exc:
        return None, str(exc) or type(exc).__name__
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("name"), str)
        or not item["name"]
        for item in models
    ):
        return None, "cannot read /api/tags (unexpected payload)"
    return {item["name"] for item in models}, ""


def _venv_roots(workspace: Path) -> list[Path]:
    candidates = [workspace / ".venv", workspace / "venv"]
    virtual_env = os.environ.get("VIRTUAL_ENV")
    if virtual_env:
        candidates.append(Path(virtual_env))
    roots: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            if not candidate.is_dir():
                continue
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _pth_paths(venv: Path) -> list[tuple[Path, Path]]:
    paths: list[tuple[Path, Path]] = []
    site_dirs = sorted(venv.glob("lib/python*/site-packages")) + sorted(
        venv.glob("Lib/site-packages")
    )
    for site_dir in site_dirs:
        for pth_file in sorted(site_dir.glob("*.pth")):
            try:
                content = pth_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line in content.splitlines():
                if (
                    not line.strip()
                    or line.startswith("#")
                    or line.startswith(("import ", "import\t"))
                ):
                    continue
                try:
                    target = (site_dir / line.rstrip()).resolve()
                    if target.is_dir():
                        paths.append((pth_file, target))
                except (OSError, ValueError):
                    continue
    return paths


def editable_install_findings(
    config: Mapping[str, Any],
    workspace: Path | str,
    config_path: Path | str = ".ai-company/config.json",
) -> list[str]:
    """Warn when a venv .pth points into this checkout while worktrees are enabled."""
    if not config.get("use_worktree", True):
        return []
    if "PYTHONPATH" in str(config.get("test_command", "")):
        return []
    ws_path = Path(workspace)
    root = ws_path.resolve()
    findings: dict[tuple[str, Path], str] = {}
    for venv in _venv_roots(ws_path):
        venv_shown = (
            venv.relative_to(root).as_posix()
            if venv.is_relative_to(root)
            else str(venv)
        )
        for pth, target in _pth_paths(venv):
            if target.is_relative_to(venv) or not target.is_relative_to(root):
                continue
            rel = target.relative_to(root).as_posix()
            hint = "$PWD" if rel == "." else f"$PWD/{rel}"
            rel_or_root = "root" if rel == "." else rel
            findings.setdefault(
                (pth.name, target),
                f"Editable install `{pth.name}` in {venv_shown} puts this checkout's "
                f"{rel_or_root} on sys.path, so tests in the run worktree import this "
                f"checkout's code instead of the worktree's. "
                f"Add `PYTHONPATH={hint}` to test_command in {config_path}.",
            )
    return list(findings.values())


def check(
    config: Mapping[str, Any],
    config_path: Path | str = ".ai-company/config.json",
    workspace: Path | None = None,
) -> list[str]:
    """Return environment findings in a stable order without changing files."""
    findings = [
        f"`{backend}` CLI not found on PATH; used by: {', '.join(roles)}. "
        f"Install it, or change those roles' routes in {config_path}."
        for backend, roles in backend_roles(config).items()
        if shutil.which(backend) is None
    ]
    findings.extend(agy_guard_findings(config))
    if workspace is not None:
        findings.extend(editable_install_findings(config, workspace, config_path))
    models = configured_ollama_models(config)
    if not models:
        return findings
    installed, reason = installed_ollama_models(config)
    if installed is None:
        url = config.get("ollama_url", "auto")
        findings.append(
            f"Cannot reach Ollama at {url}: {reason}; configured models were not checked."
        )
        return findings
    findings.extend(
        f"Ollama model `{model}` is configured but not installed. "
        f"Run `ollama pull {model}` or remove it from {config_path}."
        for model in sorted(models)
        if not ollama_client._ollama_model_matches(model, installed)
    )
    return findings
