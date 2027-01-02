"""What exists in the project, for planning roles that cannot read files."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    "__pycache__",
    "node_modules",
    "venv",
    "env",
    "build",
    "dist",
    "site-packages",
}
MAX_LISTED_FILES = 400
MAX_SCANNED_FILES = 5000
MAX_SCAN_BYTES = 512_000

_DEFINITION_RE = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+(\w+)", re.M)
_REFERENCE_RE = re.compile(
    r"<!-- REFERENCE-ONLY:START.*?<!-- REFERENCE-ONLY:END -->", re.DOTALL
)


def _reference_only_files(request_text: str) -> set[str]:
    """Docs inlined as context that the request does not otherwise name."""
    outside = _REFERENCE_RE.sub("", request_text)
    return {
        Path(name).as_posix()
        for block in _REFERENCE_RE.findall(request_text)
        for name in re.findall(r"^## (.+\.md)$", block, re.M)
        if name not in outside
    }


def _walk_files(root: Path) -> list[str]:
    files: list[str] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")
        )
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            files.append((Path(current) / name).relative_to(root).as_posix())
            # ponytail: files past this cap are neither listed nor counted
            if len(files) >= MAX_SCANNED_FILES:
                return files
    return files


def _mentioned_names(text: str) -> set[str]:
    """Identifiers in `text` that look like code (snake_case or CamelCase)."""
    return {
        name
        for name in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", text)
        if "_" in name or any(c.isupper() for c in name[1:])
    }


def _definitions(root: Path, files: list[str], names: set[str]) -> list[str]:
    lines = []
    for relative in files if names else []:
        if not relative.endswith(".py"):
            continue
        path = root / relative
        try:
            if not path.is_file() or path.stat().st_size > MAX_SCAN_BYTES:
                continue
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue  # best-effort context: an unreadable file fails nothing
        found = [n for n in _DEFINITION_RE.findall(source) if n in names]
        if found:
            lines.append(f"- {relative}: {', '.join(dict.fromkeys(found))}")
    return lines


def project_file_inventory(root: Path, request_text: str) -> str:
    reference = _reference_only_files(request_text)
    files = [path for path in _walk_files(root) if path not in reference]
    if not files:
        return "(no project files found)"
    definitions = _definitions(root, files, _mentioned_names(request_text))
    lines = ["Definitions of names mentioned in the request:", *definitions]
    lines += ["Project files:", *(f"- {path}" for path in files[:MAX_LISTED_FILES])]
    if len(files) > MAX_LISTED_FILES:
        hidden = len(files) - MAX_LISTED_FILES
        lines.append(f"(list truncated: {hidden} more files not shown)")
    # A non-UTF-8 file name would otherwise make the prompt unencodable.
    return "\n".join(lines).encode("utf-8", "replace").decode("utf-8")


def missing_target_files(
    tasks: list[dict[str, Any]], bases: list[Path], allowed: set[str]
) -> list[str]:
    """Target paths that exist under no base and that nothing declares as new."""
    allowed = {Path(path).as_posix() for path in allowed}
    missing: dict[str, None] = {}
    for task in tasks:
        new_files = task.get("new_files")
        if not isinstance(new_files, list):
            new_files = []
        declared = {Path(p).as_posix() for p in new_files if isinstance(p, str)}
        for path in task["target_files"]:
            key = Path(path).as_posix()
            if key in allowed or key in declared:
                continue
            if not any((base / path).exists() for base in bases):
                missing[path] = None
    return list(missing)


def with_final_newline(text: str) -> str:
    """Return stripped text plus one line break in its own CRLF/LF style."""
    return text + ("\r\n" if "\r\n" in text else "\n")


def write_text_keeping_crlf(path: Path, text: str) -> None:
    """Write text; keep CRLF endings when the existing file uses only CRLF."""
    raw = path.read_bytes() if path.is_file() else b""
    crlf = b"\n" in raw and raw.count(b"\r\n") == raw.count(b"\n")
    if crlf:
        text = text.replace("\r\n", "\n")  # avoid \r\r\n from CRLF model output
    path.write_text(text, encoding="utf-8", newline="\r\n" if crlf else None)
