"""Program-side normalization of the Assistant's CHANGELOG reply."""

from __future__ import annotations

import re
from pathlib import Path

from orchestrator.core.project_files import write_text_keeping_crlf

_DATE = r"\d{4}-\d{2}-\d{2}"
_SKIP_LINE = re.compile(
    r"^(#|\||\*\*[^*]+\*\*:?$)|^[-*+]?\s*\**(date|time|committer|author|version)\**\s*:",
    re.IGNORECASE,
)
_BRACKET_PREFIX = re.compile(
    rf"^`?\[[^\]]*{_DATE}[^\]]*\]\s*"
)  # also inside a code span wrapping the line
_META_LABEL = re.compile(
    r"^\*\*(summary|description|changes?|entry|changelog|note)\s*:?\*\*\s*:?\s*",
    re.IGNORECASE,
)
_LINK_TAIL = re.compile(
    r"\s*<https?://.*$"
)  # a model-added link and whatever follows it
_LEVEL_PREFIX = re.compile(r"^(INFO|DEBUG|WARNING|WARN|ERROR)\s*[-:]\s*", re.IGNORECASE)
_TIMESTAMP_CORE = rf"{_DATE}(?:[ T]\d{{1,2}}:\d{{2}}(?::\d{{2}})?)?"
# A date with its own [..] / (..) / **..** wrapper, so no empty wrapper is left.
_TIMESTAMP = re.compile(
    rf"(\*\*)?(?:\[{_TIMESTAMP_CORE}\]|\({_TIMESTAMP_CORE}\)|{_TIMESTAMP_CORE})(?(1)\*\*)"
)
_LEADING_SEPARATOR = re.compile(r"^[:\-–—]+(?=\s|$)\s*")
_BULLET = re.compile(r"^([-*+]|\d+[.)])(?:\s+|$)")
_UNRELEASED = re.compile(r"^##\s+\[?unreleased\]?", re.IGNORECASE)
_RUN_MARKER_TAIL = re.compile(r"\s*<!-- ai-company-run: [^>]*-->\s*$")


def entry_line(reply: str) -> str:
    """Return the first usable entry of ``reply`` as ``- text``, or ``""``."""
    for raw in reply.splitlines():
        line = raw.strip()
        if not line or line.startswith("```") or _SKIP_LINE.search(line):
            continue
        prefix = _BRACKET_PREFIX.match(line)
        if prefix:
            line = line[prefix.end() :]
            if prefix.group(0).startswith("`") and line.endswith("`"):
                line = line[:-1]  # the code span closed at the end of the line
        line = _LEVEL_PREFIX.sub("", line)
        line, dated = _TIMESTAMP.subn("", line)
        line = _LINK_TAIL.sub("", line)
        line = _BULLET.sub("", line.strip())
        if dated:
            line = _LEADING_SEPARATOR.sub("", line)
        line = _META_LABEL.sub("", line)
        text = re.sub(r"\s+", " ", line).strip()
        if text:
            return "- " + text
    return ""


def _section_bounds(lines: list[str], start: int) -> int:
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("## "):
            return index
    return len(lines)


def _anchor_index(lines: list[str], start: int, line: str) -> int:
    end = _section_bounds(lines, start)
    wanted = (
        ("fixed", "changed") if re.search(r"(?i)\bfix", line) else ("changed", "fixed")
    )
    for name in wanted:
        for index in range(start + 1, end):
            if re.match(rf"(?i)^###\s+{name}\b", lines[index]):
                return index
    return start


def insert_entry(existing: str, line: str) -> str:
    """Insert ``line`` under ``## [Unreleased]``; append when there is none."""
    if not existing:
        return line + "\n"
    lines = existing.splitlines()
    start = next((i for i, text in enumerate(lines) if _UNRELEASED.match(text)), None)
    if start is None:
        return existing + "\n\n" + line + "\n"
    anchor = _anchor_index(lines, start, line)
    position = anchor + 1
    while position < len(lines) and not lines[position].strip():
        position += 1
    rest = lines[position:]
    tail = [""] if rest and rest[0].startswith("#") else []
    merged = lines[: anchor + 1] + ["", line] + tail + rest
    return "\n".join(merged) + "\n"


def _has_line(existing: str, line: str) -> bool:
    return any(
        _RUN_MARKER_TAIL.sub("", raw).strip() == line for raw in existing.splitlines()
    )


def write_entry(path: Path, reply: str, marker: str | None = None) -> bool:
    """Write one normalized entry line; return whether the file changed."""
    from orchestrator.core.state import log_info, log_warning

    line = entry_line(reply)
    if not line:
        log_warning(
            "Assistant CHANGELOG reply had no usable entry; CHANGELOG.md not updated."
        )
        return False
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if (marker in existing) if marker else _has_line(existing, line):
        log_info("CHANGELOG.md already has this entry; not written again.")
        return False
    new_line = f"{line} {marker}" if marker else line
    write_text_keeping_crlf(path, insert_entry(existing, new_line))
    return True
