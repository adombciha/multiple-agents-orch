from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from orchestrator.roles.base_agent import BaseAgent

MAX_CHANGELOG_LINES = 40
MAX_CHANGELOG_DIFF_CHARS = 5000


def _diff_changed_files(diff_patch: str) -> list[str]:
    """Return every changed path mentioned in a unified diff, preserving order."""
    files: list[str] = []
    seen: set[str] = set()
    for line in diff_patch.splitlines():
        match = re.match(r"^diff --git a/.+ b/(.+)$", line)
        path = match.group(1) if match else ""
        if not path and line.startswith("+++ b/"):
            path = line[6:]
        elif not path and line.startswith("--- a/"):
            path = line[6:]
        if path and path != "/dev/null" and path not in seen:
            seen.add(path)
            files.append(path)
    return files


def _format_diff_for_changelog(diff_patch: str) -> str:
    if len(diff_patch) <= MAX_CHANGELOG_DIFF_CHARS:
        return f"Diff:\n{diff_patch}"
    changed = _diff_changed_files(diff_patch)
    file_block = (
        "\nChanged files (complete list):\n"
        + "\n".join(f"- {path}" for path in changed)
        if changed
        else ""
    )
    return (
        f"Diff (truncated to first {MAX_CHANGELOG_DIFF_CHARS} of {len(diff_patch)} "
        f"characters; inspect the complete changed files list below):\n"
        f"{diff_patch[:MAX_CHANGELOG_DIFF_CHARS]}{file_block}"
    )


def _relativize_paths(text: str, roots: list[Path]) -> str:
    candidates: set[str] = set()
    for root in roots:
        for variant in (root, root.resolve()):
            cleaned = str(variant).rstrip("/")
            if cleaned:
                candidates.add(cleaned)
    for root_str in sorted(candidates, key=len, reverse=True):
        text = re.sub(r"(?:file://)?" + re.escape(root_str) + r"/", "", text)
    home_variants = {
        str(variant).rstrip("/")
        for variant in (Path.home(), Path.home().resolve())
        if str(variant).rstrip("/")
    }
    for home_str in sorted(home_variants, key=len, reverse=True):
        text = re.sub(r"(?:file://)?" + re.escape(home_str), "~", text)
    return re.sub(r"file://", "", text)


def _trim_to_entry(text: str) -> str:
    """Keep the first entry: stop at a table, or at a #/## heading once body text is kept.

    Leading headings (`# Changelog`, `## [Unreleased]`) never end the entry on their
    own, and a fenced code block is kept whole and always closed.
    """
    kept: list[str] = []
    has_body = False
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            has_body = True
        elif not in_fence:
            if stripped.startswith("|"):
                break
            if has_body and re.match(r"^#{1,2}\s", stripped):
                break
            if stripped and not stripped.startswith("#"):
                has_body = True
        kept.append(line)
        if len(kept) >= MAX_CHANGELOG_LINES:
            break
    if in_fence:
        kept.append("```")
    return "\n".join(kept).strip()


class AssistantAgent(BaseAgent):

    def generate_changelog(self, summary: str, diff_patch: str) -> str:
        diff_section = _format_diff_for_changelog(diff_patch)
        changelog_prompt = f"""Please generate a CHANGELOG entry for the following completed task.\n\nSummary:\n{summary}\n\n{diff_section}"""
        changelog_system = (
            "You are the project Assistant. You write concise, professional "
            "markdown CHANGELOG entries. Reply with a single short CHANGELOG "
            "entry only, using repo-relative paths, no tables and no "
            "verification or token sections."
        )
        entry = self.call_agent("assistant", changelog_prompt, changelog_system)
        normalized = "\n".join(line.rstrip() for line in entry.splitlines()).strip()
        sanitized = _trim_to_entry(
            _relativize_paths(
                normalized,
                [
                    self.orchestrator.ai_dir / "worktree",
                    self.orchestrator.workspace,
                ],
            )
        )
        if sanitized != normalized:
            from orchestrator.core.log import log_warning

            log_warning(
                "Assistant CHANGELOG reply looked like a full report; kept only"
                " the first entry."
            )
        return sanitized

    def generate_meeting_memory(
        self,
        request: str,
        summary: str,
        tasks: list[dict[str, Any]],
        qa_report: str,
        review: str,
        diff_stat: str,
    ) -> str:
        prompt = f"""Create durable meeting memory for the next human or agent taking over this project. Write in the same language as the original request.

Original Request:
{request}

Final Report:
{summary}

Completed Tasks:
{tasks}

QA Result:
{qa_report}

Code Review Result:
{review}

Changed Files:
{diff_stat}

Use exactly these Markdown sections:
## Outcome
## Decisions and Rationale
## Verification Evidence
## Remaining Risks or Follow-ups
## Next-session Handoff

State only facts supported by the supplied material. Keep it concise but specific."""
        return self.call_agent(
            "assistant",
            prompt,
            "You are the project Assistant. Preserve concise, factual project memory for humans.",
        )
