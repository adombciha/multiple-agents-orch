"""Bounded same-route retry when AGY returns empty SUCCESS after a denied tool."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from typing import Any

from orchestrator.core import log

TOOL_DENIED_MARKERS = ("permission check failed", "user denied permission")


def _last_result_event(stdout: str) -> dict[str, Any] | None:
    for line in reversed(stdout.splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("event") == "result":
            final = event.get("result")
            return final if isinstance(final, dict) else None
    return None


def is_denied_empty_result(
    result: subprocess.CompletedProcess[str],
    response_schema: dict[str, Any] | None,
) -> bool:
    """Return True when AGY exited 0 with SUCCESS and empty output after tool denial."""
    if result.returncode != 0:
        return False
    combined = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
    if not any(marker in combined for marker in TOOL_DENIED_MARKERS):
        return False
    final = _last_result_event(result.stdout or "")
    if final is None or final.get("status") != "SUCCESS":
        return False
    if response_schema is not None:
        if "structured_output" in final:
            structured = final["structured_output"]
            if not (isinstance(structured, str) and not structured.strip()):
                return False
        text = final.get("response")
        return text is None or (isinstance(text, str) and not text.strip())
    text = final.get("response")
    return isinstance(text, str) and not text.strip()


def denied_tool_retry_prompt(full_prompt: str, *, role: str, structured: bool) -> str:
    """Append a single-retry notice explaining that sandbox denied tool execution."""
    if role == "reviewer" or "Test Results:" in full_prompt:
        context_note = (
            "QA test results (test_results.txt), the QA report, and the Git diff "
            "are already attached in this request."
        )
    else:
        context_note = "All required project context is already completely attached in this request."
    format_note = (
        "Return only valid JSON matching the supplied schema (via the finish tool)."
        if structured
        else "Return the required text response directly."
    )
    return (
        f"{full_prompt}\n\n"
        "RETRY AFTER DENIED TOOL: Your previous call attempted to run a command or tool "
        "that was denied by the sandbox, resulting in an empty final response. "
        "The sandbox prohibits running commands. "
        f"{context_note} "
        "Do not call run_command or any shell/workspace tool; rely only on the supplied "
        f"content. {format_note}"
    )


def run_with_denied_tool_retry(
    invoke: Callable[[str], subprocess.CompletedProcess[str]],
    full_prompt: str,
    *,
    role: str,
    allow_retry: bool,
    response_schema: dict[str, Any] | None,
) -> subprocess.CompletedProcess[str]:
    """Invoke AGY once, retrying at most once on denied-tool empty SUCCESS results."""
    result = invoke(full_prompt)
    if allow_retry and is_denied_empty_result(result, response_schema):
        log.log_warning(
            f"AGY returned empty SUCCESS for {role} after a sandbox-denied tool; "
            "retrying once on the same route and model."
        )
        retry_prompt = denied_tool_retry_prompt(
            full_prompt,
            role=role,
            structured=response_schema is not None,
        )
        result = invoke(retry_prompt)
    return result
