"""File-block, edit-block, and Markdown section parsing and safe writing."""

from __future__ import annotations

import ast
import difflib
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.core.project_files import (
    with_final_newline,
    write_text_keeping_crlf,
)

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+\S")
# A backtick fence's info string has no backtick: ```x``` is inline code.
_MD_FENCE_RE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})")


def _trim_blank_edges(text: str) -> str:
    """Drop leading blank lines and trailing whitespace, keeping the first
    line's indentation."""
    return re.sub(r"\A(?:[ \t]*\r?\n)+", "", text).rstrip()


def _markdown_fence_wraps_whole(lines: list[str]) -> bool:
    """Whether the fence opening on the first line wraps the whole Markdown
    file, rather than being the file's own first code block."""
    ticks = len(lines[0]) - len(lines[0].lstrip("`"))
    closing = re.compile(rf"^ {{0,3}}`{{{ticks},}}[ \t]*$")
    if not closing.match(lines[-1]):
        return False
    # Models wrap whole Markdown files this way, inner code blocks included.
    if lines[0][ticks:].strip().lower() in {"markdown", "md"}:
        return True
    first_close = next(i for i in range(1, len(lines)) if closing.match(lines[i]))
    return first_close == len(lines) - 1


def _unwrap_file_block(filepath: str, content: str) -> str:
    """Return a FILE_START body without the code fence a model put around it."""
    content = _trim_blank_edges(content)
    lines = content.splitlines()
    if not lines or not lines[0].startswith("```"):
        return content
    is_markdown = Path(filepath).suffix.lower() == ".md"
    if is_markdown and len(lines) > 1 and not _markdown_fence_wraps_whole(lines):
        return content
    inner = lines[1:]
    if inner and inner[-1].startswith("```"):
        inner = inner[:-1]
    return _trim_blank_edges("\n".join(inner))


def _bare_markdown_match(
    text: str, allowed_files: list[str] | None
) -> list[tuple[str, str]]:
    """A marker-less Markdown reply is the whole file when the task has one target."""
    if not allowed_files or len(allowed_files) != 1:
        return []
    filepath = str(Path(allowed_files[0]))
    candidate = text.strip()
    if Path(filepath).suffix.lower() != ".md" or not candidate.startswith("#"):
        return []
    if candidate.startswith("```") and candidate.endswith("```"):
        candidate = "\n".join(candidate.splitlines()[1:-1]).strip()
    return [(filepath, candidate)]


def _markdown_heading_indices(lines: list[str]) -> list[int]:
    """Indices of heading lines, skipping fenced code blocks: a `# comment`
    in a shell example is not a section boundary."""
    indices = []
    fence = ""
    for index, line in enumerate(lines):
        line = line.rstrip("\r\n")
        marker = _MD_FENCE_RE.match(line)
        if fence:
            if (
                marker is not None
                and marker.group(1).startswith(fence)
                and line.strip() == marker.group(1)
            ):
                fence = ""
        elif marker:
            fence = marker.group(1)
        elif _MD_HEADING_RE.match(line):
            indices.append(index)
    return indices


def _markdown_section_end(lines: list[str], heading_index: int, level: int) -> int:
    for index in _markdown_heading_indices(lines):
        if index > heading_index:
            match = _MD_HEADING_RE.match(lines[index])
            if match is not None and len(match.group(1)) <= level:
                return index
    return len(lines)


def _parse_error(filepath: str, content: str) -> str | None:
    """Reject generated content that does not even parse, so a malformed
    response is retried instead of written to disk. The [FILE_START:] marker
    protocol is built from square brackets, which pushes models into emitting
    Markdown-escaped `\\[` / `\\]` inside the payload -- fine as Markdown,
    a SyntaxError as Python -- and a single such write breaks pytest
    collection for the whole suite, hiding every other result behind it."""
    suffix = Path(filepath).suffix.lower()
    try:
        if suffix == ".py":
            ast.parse(content)
        elif suffix == ".json":
            json.loads(content)
    except SyntaxError as error:
        lines = content.splitlines()
        start = max((error.lineno or 1) - 3, 0)
        end = min((error.lineno or 1) + 2, len(lines))
        excerpt = " | ".join(
            f"{index + 1}: {lines[index]}" for index in range(start, end)
        )
        return f"{error}; generated lines: {excerpt[:500]}"
    except ValueError as error:
        return str(error)
    return None


def _splice_edits(original: str, spans: list[tuple[int, int, str]]) -> str:
    """Apply non-overlapping (start, end, new) spans located in `original`."""
    updated = original
    for start, end, new in sorted(spans, key=lambda span: span[0], reverse=True):
        updated = updated[:start] + new + updated[end:]
    return updated


def _splice_section(lines: list[str], start: int, end: int, content: str) -> str:
    """Replace lines[start:end] with a section body; add no blank line at end of file."""
    tail = "".join(lines[end:])
    return "".join(lines[:start]) + f"\n{content}\n" + (f"\n{tail}" if tail else "")


def _current_file_excerpt(filepath: str, original: str, old: str) -> str:
    source_lines = original.splitlines()
    old_lines = old.splitlines()
    if not source_lines:
        return ""

    normalized_source = [line.strip() for line in source_lines]
    normalized_old = [line.strip() for line in old_lines]
    match = max(
        difflib.SequenceMatcher(
            None, normalized_old, normalized_source
        ).get_matching_blocks(),
        key=lambda block: block.size,
    )
    if match.size:
        focus = match.b + match.size - 1
    else:
        anchors = sorted(
            (line for line in normalized_old if line), key=len, reverse=True
        )
        close = (
            difflib.get_close_matches(anchors[0], normalized_source, n=1, cutoff=0.5)
            if anchors
            else []
        )
        focus = normalized_source.index(close[0]) if close else 0

    start = max(0, focus - 5)
    end = min(len(source_lines), start + 12)
    if end - start < 12:
        start = max(0, end - 12)
    excerpt = "\n".join(
        f"{index + 1}: {source_lines[index][:140]}" for index in range(start, end)
    )
    return (f"Current {filepath} excerpt (lines {start + 1}-{end}):\n{excerpt}")[:1000]


def markdown_headings(base_dir: Path, filepath: str) -> list[str]:
    path = base_dir / filepath
    if path.suffix.lower() != ".md" or not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [lines[index] for index in _markdown_heading_indices(lines)]


def section_heading_for_file(
    base_dir: Path,
    filepath: str,
    requested_heading: str | None,
    reference_headings: list[str] | None = None,
) -> str | None:
    headings = markdown_headings(base_dir, filepath)
    if not requested_heading:
        return None
    if requested_heading in headings:
        return requested_heading
    if reference_headings and requested_heading in reference_headings:
        index = reference_headings.index(requested_heading)
        if index < len(headings):
            return headings[index]
    return None


def file_scoped_contract(
    base_dir: Path, filepath: str, heading: str | None
) -> dict[str, Any]:
    """Pick the narrowest output contract a single-file FIX task can meet.
    Rewriting a whole existing Markdown doc means reproducing every heading
    verbatim or parse_and_write_files discards the response, so a revision
    touching several unrelated sections -- nothing to pin a single heading
    on -- fails that check on every route and burns the task's entire retry
    budget without ever writing a byte. An OLD/NEW edit leaves everything it
    does not touch alone, satisfying the same check for free."""
    if heading:
        return {
            "format": "markdown_section_replacements",
            "response_must_start_with": "[SECTION_EDIT_START:",
            "allow_prose": False,
        }
    if (base_dir / filepath).is_file():
        return {
            "format": "file_edits",
            "response_must_start_with": "[FILE_EDIT_START:",
            "allow_prose": False,
        }
    return {
        "format": "file_blocks",
        "response_must_start_with": "[FILE_START:",
        "allow_prose": False,
    }


def reference_headings_for_fix_task(
    tasks: Sequence[Mapping[str, Any]],
    task: Mapping[str, Any],
    base_dir: Path,
) -> list[str]:
    requested_heading = task.get("section_heading")
    if not requested_heading:
        return []
    task_root = re.sub(r"-\d+$", "", str(task.get("id", "")))
    candidates = [task]
    candidates.extend(
        candidate
        for candidate in tasks
        if candidate is not task
        and re.sub(r"-\d+$", "", str(candidate.get("id", ""))) == task_root
    )
    for candidate in candidates:
        for filepath in candidate.get("target_files", []):
            headings = markdown_headings(base_dir, filepath)
            if requested_heading in headings:
                return headings
    return []


def parse_and_write_files(
    orchestrator: AgentOrchestrator,
    text: str,
    allowed_files: list[str] | None = None,
    dry_run: bool = False,
    allowed_heading: str | None = None,
    allow_markdown_heading_changes: bool = False,
    validation_errors: list[str] | None = None,
) -> list[str]:
    from orchestrator.core.log import log_success, log_warning

    if not dry_run and orchestrator.state.get("state") == "IMPLEMENTING":
        orchestrator.prepare_implementation()

    def reject(message: str, retry_context: str | None = None) -> None:
        log_warning(message)
        if validation_errors is not None:
            validation_errors.append(message)
            if retry_context:
                validation_errors.append(retry_context)

    pattern = re.compile(
        r"^[ \t]*\[FILE_START:[ \t]*([^\]\r\n]+)\][ \t]*\r?\n(.*?)"
        r"^[ \t]*\[FILE_END:[ \t]*\1\][ \t]*(?=\r?$)",
        re.DOTALL | re.MULTILINE,
    )
    matches = pattern.findall(text)
    edit_pattern = re.compile(
        r"^[ \t]*\[FILE_EDIT_START:[ \t]*([^\]\r\n]+)\][ \t]*\r?\n"
        r"[ \t]*\[OLD\][ \t]*\r?\n(.*?)"
        r"^[ \t]*\[NEW\][ \t]*\r?\n(.*?)"
        r"^[ \t]*\[FILE_EDIT_END:[ \t]*\1\][ \t]*(?=\r?$)",
        re.DOTALL | re.MULTILINE,
    )
    edits = edit_pattern.findall(text)
    section_pattern = re.compile(
        r"^[ \t]*\[SECTION_EDIT_START:[ \t]*([^\]\r\n]+)\][ \t]*\r?\n"
        r"[ \t]*\[HEADING\][ \t]*\r?\n(.*?)"
        r"^[ \t]*\[CONTENT\][ \t]*\r?\n(.*?)"
        r"^[ \t]*\[SECTION_EDIT_END:[ \t]*\1\][ \t]*(?=\r?$)",
        re.DOTALL | re.MULTILINE,
    )
    section_edits = section_pattern.findall(text)
    if not matches and not edits and not section_edits:
        matches = _bare_markdown_match(text, allowed_files)
    allowed = (
        {str(Path(path)) for path in allowed_files}
        if allowed_files is not None
        else None
    )
    if allowed is not None and any(
        str(Path(block[0].strip())) not in allowed
        for block in (*matches, *edits, *section_edits)
    ):
        reject("Rejecting response with files outside the task contract.")
        return []

    written_files = []
    for filepath_str, content in matches:
        filepath_str = filepath_str.strip()
        if allowed_heading:  # "" from a planner means no section
            reject(
                f"Skipping full-file block for a section-scoped task: {filepath_str}; "
                "return [SECTION_EDIT_START:] blocks"
            )
            continue
        content = _unwrap_file_block(filepath_str, content)
        if not content:
            reject(f"Skipping empty file content: {filepath_str}")
            continue

        # Determine base directory
        base_dir = orchestrator.workspace
        if orchestrator.config.get("use_worktree", True):
            wt_path = orchestrator.ai_dir / "worktree"
            if wt_path.exists():
                base_dir = wt_path

        target_path = (base_dir / filepath_str).resolve()
        # Safety check: ensure it is inside base_dir
        if base_dir not in target_path.parents and target_path != base_dir:
            reject(f"Skipping file write outside target directory: {filepath_str}")
            continue
        if target_path.suffix.lower() == ".md" and target_path.exists():
            original = target_path.read_text(encoding="utf-8")
            if content.replace("\r\n", "\n") == _trim_blank_edges(original):
                reject(f"Skipping unchanged file response: {filepath_str}")
                continue
            lines = original.splitlines()
            headings = [lines[i] for i in _markdown_heading_indices(lines)]
            if (
                any(heading not in content for heading in headings)
                and not allow_markdown_heading_changes
            ):
                reject(
                    f"Skipping Markdown rewrite that removes existing headings: {filepath_str}"
                )
                continue

        parse_error = _parse_error(filepath_str, content)
        if parse_error:
            reject(
                f"Skipping file whose content does not parse: {filepath_str}: {parse_error}"
            )
            continue

        if dry_run:
            written_files.append(filepath_str)
            continue

        target_path.parent.mkdir(parents=True, exist_ok=True)
        write_text_keeping_crlf(target_path, with_final_newline(content))
        written_files.append(filepath_str)
        log_success(f"Developer wrote file: {filepath_str}")

    # Every OLD is located in the file as it was before this response, so
    # the dry run and the real write accept exactly the same edits.
    edit_originals: dict[Path, str] = {}
    edit_spans: dict[Path, list[tuple[int, int, str]]] = {}
    for filepath_str, old, new in edits:
        filepath_str = filepath_str.strip()
        old = old.strip("\n")
        new = new.strip("\n")
        if re.search(r"(?m)^\s*\[(?:OLD|NEW)\]\s*$", old + "\n" + new):
            reject(f"Skipping edit with nested OLD/NEW marker: {filepath_str}")
            continue
        if allowed is not None and str(Path(filepath_str)) not in allowed:
            reject(f"Skipping file not declared by task contract: {filepath_str}")
            continue

        base_dir = orchestrator.workspace
        worktree = orchestrator.ai_dir / "worktree"
        if orchestrator.config.get("use_worktree", True) and worktree.exists():
            base_dir = worktree
        target_path = (base_dir / filepath_str).resolve()
        if base_dir not in target_path.parents or not target_path.is_file():
            reject(f"Skipping edit for missing or unsafe file: {filepath_str}")
            continue

        if target_path not in edit_originals:
            edit_originals[target_path] = target_path.read_text(encoding="utf-8")
        original = edit_originals[target_path]
        old_matches = original.count(old) if old else 0
        if old_matches != 1:
            message = (
                f"Skipping edit whose OLD text is not unique: {filepath_str} "
                f"(matched {old_matches} times)"
            )
            reject(
                message,
                _current_file_excerpt(filepath_str, original, old)
                if old_matches == 0
                else None,
            )
            continue
        start = original.index(old)
        span = (start, start + len(old), new)
        spans = edit_spans.get(target_path, [])
        if span in spans:
            continue
        if any(begin < span[1] and start < end for begin, end, _ in spans):
            reject(
                f"Skipping edit that overlaps another edit in the same file: {filepath_str}"
            )
            continue
        if old == new:
            reject(f"Skipping unchanged edit response: {filepath_str}")
            continue
        updated = _splice_edits(original, [*spans, span])
        lines = original.splitlines()
        headings = [lines[i] for i in _markdown_heading_indices(lines)]
        if (
            target_path.suffix.lower() == ".md"
            and not allow_markdown_heading_changes
            and any(heading not in updated for heading in headings)
        ):
            reject(
                f"Skipping Markdown edit that removes existing headings: {filepath_str}"
            )
            continue
        parse_error = _parse_error(filepath_str, updated)
        if parse_error:
            reject(
                f"Skipping edit whose result does not parse: {filepath_str}: {parse_error}"
            )
            continue
        edit_spans[target_path] = [*spans, span]
        if not dry_run:
            write_text_keeping_crlf(target_path, updated)
            log_success(f"Developer edited file: {filepath_str}")
        written_files.append(filepath_str)

    for filepath_str, heading, content in section_edits:
        filepath_str = filepath_str.strip()
        heading = heading.strip()
        content = content.strip("\n")
        if not content.strip():
            reject(f"Skipping empty section content: {filepath_str}: {heading}")
            continue
        if allowed is not None and str(Path(filepath_str)) not in allowed:
            reject(f"Skipping file not declared by task contract: {filepath_str}")
            continue
        if allowed_heading and heading != allowed_heading:
            if not heading:
                heading = allowed_heading
            else:
                reject(f"Skipping section not declared by task contract: {heading}")
                continue
        if allowed_heading is None:
            reject(f"Skipping section block for a file-level task: {filepath_str}")
            continue

        base_dir = orchestrator.workspace
        worktree = orchestrator.ai_dir / "worktree"
        if orchestrator.config.get("use_worktree", True) and worktree.exists():
            base_dir = worktree
        target_path = (base_dir / filepath_str).resolve()
        if base_dir not in target_path.parents or not target_path.is_file():
            reject(f"Skipping section edit for missing or unsafe file: {filepath_str}")
            continue

        original = target_path.read_text(encoding="utf-8")
        lines = original.splitlines(keepends=True)
        heading_indices = _markdown_heading_indices(lines)
        indices = [i for i in heading_indices if lines[i].rstrip("\r\n") == heading]
        heading_match = re.match(r"^(#{1,6})\s+\S", heading)
        if len(indices) != 1 or not heading_match:
            reject(
                f"Skipping edit whose heading is missing or ambiguous: {filepath_str}: {heading}"
            )
            continue
        start = indices[0] + 1
        level = len(heading_match.group(1))
        end = _markdown_section_end(lines, indices[0], level)
        original_body = "".join(lines[start:end]).strip()
        if content.strip() == original_body:
            reject(f"Skipping unchanged section response: {filepath_str}: {heading}")
            continue
        updated = _splice_section(lines, start, end, content)
        if updated == original:
            reject(f"Skipping unchanged section response: {filepath_str}: {heading}")
            continue
        headings = [lines[i].rstrip("\r\n") for i in heading_indices]
        if any(existing_heading not in updated for existing_heading in headings):
            reject(
                f"Skipping Markdown section edit that removes existing headings: {filepath_str}"
            )
            continue
        parse_error = _parse_error(filepath_str, updated)
        if parse_error:
            reject(
                f"Skipping section edit whose result does not parse: {filepath_str}: {parse_error}"
            )
            continue
        if not dry_run:
            write_text_keeping_crlf(target_path, updated)
            log_success(f"Developer edited section {heading} in {filepath_str}")
        written_files.append(filepath_str)
    return list(dict.fromkeys(written_files))
