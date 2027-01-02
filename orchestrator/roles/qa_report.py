"""QA structured JSON schema, validation, diagnostics, and report rendering."""

from __future__ import annotations

import json
import tempfile
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from orchestrator.core.types import QAFinding, QAResponse

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

QA_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["PASSED", "FAILED"]},
        "summary": {"type": "string", "minLength": 1},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["code", "process", "environment"],
                    },
                    **{
                        key: {"type": "string"}
                        for key in ("file", "requirement", "evidence", "fix")
                    },
                },
                "required": ["kind", "file", "requirement", "evidence", "fix"],
                "additionalProperties": False,
            },
        },
        "dependency_install_needed": {"type": ["string", "null"]},
        "test_command_suggestion": {"type": ["string", "null"]},
    },
    "required": [
        "status",
        "summary",
        "findings",
        "dependency_install_needed",
        "test_command_suggestion",
    ],
    "additionalProperties": False,
}


def _clip_utf8_repr(text: str, max_bytes: int) -> str:
    """Return repr(text) clipped to a prefix whose UTF-8 repr fits in max_bytes."""
    text = text[:max_bytes]
    if len(repr(text).encode("utf-8")) <= max_bytes:
        return repr(text)
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(repr(text[:mid]).encode("utf-8")) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return repr(text[:lo])


def _passed_conflict(data: QAResponse) -> str | None:
    """Describe why a PASSED verdict contradicts findings or a missing dependency."""
    if data["status"] != "PASSED":
        return None
    findings = data["findings"]
    dep = data["dependency_install_needed"]
    if not findings and not dep:
        return None
    target_limit = 55 if (findings and dep) else 80
    detail_limit = 55 if (findings and dep) else 120
    parts = []
    if findings:
        first = findings[0]
        target = _clip_utf8_repr(first["file"] or first["requirement"], target_limit)
        fix = _clip_utf8_repr(first["fix"], detail_limit)
        parts.append(
            f"findings lists {len(findings)} finding(s), first: "
            f"kind={first['kind']!r}, file={target}, fix={fix}"
        )
    if dep:
        parts.append(
            f"dependency_install_needed is {_clip_utf8_repr(dep, detail_limit)}"
        )
    return (
        "status is PASSED but "
        + "; ".join(parts)
        + " — these cannot both hold: return FAILED keeping the grounded "
        "findings/dependency, or PASSED with an empty findings array and null "
        "dependency_install_needed"
    )


def render_qa_json(response: str) -> str:
    """Validate structured output before rendering the existing report format."""
    data = json.loads(response)
    if not isinstance(data, dict) or set(data) != set(QA_RESPONSE_SCHEMA["required"]):
        raise ValueError("QA JSON fields do not match the schema")
    if (
        data["status"] not in {"PASSED", "FAILED"}
        or not isinstance(data["summary"], str)
        or not data["summary"].strip()
        or not isinstance(data["findings"], list)
    ):
        raise ValueError("Invalid QA status, summary or findings")
    for item in data["findings"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"kind", "file", "requirement", "evidence", "fix"}
            or not all(isinstance(value, str) for value in item.values())
            or item["kind"] not in {"code", "process", "environment"}
        ):
            raise ValueError("Invalid QA finding")
    for key in ("dependency_install_needed", "test_command_suggestion"):
        if data[key] is not None and (
            not isinstance(data[key], str) or not data[key].strip() or "\n" in data[key]
        ):
            raise ValueError("Invalid QA diagnostic field")
    validated = cast(QAResponse, data)
    conflict = _passed_conflict(validated)
    if conflict:
        raise ValueError(conflict)
    report = f"QA_STATUS: {validated['status']}\n" + " ".join(
        validated["summary"].splitlines()
    )
    report += "\nQA_FINDINGS: " + json.dumps(validated["findings"], ensure_ascii=False)
    if validated["dependency_install_needed"]:
        report += (
            f"\nDEPENDENCY_INSTALL_NEEDED: {validated['dependency_install_needed']}"
        )
    if validated["test_command_suggestion"]:
        report += f"\nTEST_COMMAND_SUGGESTION: {validated['test_command_suggestion']}"
    return report


def qa_verdict(report: str) -> str | None:
    if not isinstance(report, str):
        return None
    lines = [line.strip() for line in report.splitlines() if line.strip()]
    if not lines or lines[0] not in {"QA_STATUS: PASSED", "QA_STATUS: FAILED"}:
        return None
    if any(line.startswith("QA_STATUS:") for line in lines[1:]):
        return None
    if lines[0].endswith("FAILED") and not any(
        line
        and not line.startswith(
            ("DEPENDENCY_INSTALL_NEEDED:", "TEST_COMMAND_SUGGESTION:")
        )
        for line in lines[1:]
    ):
        return None
    return lines[0].split(": ", 1)[1]


def qa_code_findings(
    report: str, targets: list[str], evidence: str, request: str
) -> list[QAFinding]:
    """Only grounded, in-scope code findings may become Developer instructions."""
    lines = [
        line.strip()[len("QA_FINDINGS:") :].strip()
        for line in report.splitlines()
        if line.strip().startswith("QA_FINDINGS:")
    ]
    if len(lines) != 1:
        return []
    try:
        findings = json.loads(lines[0])
    except (TypeError, ValueError):
        return []
    if not isinstance(findings, list):
        return []
    return cast(
        list[QAFinding],
        [
            item
            for item in findings
            if isinstance(item, dict)
            and item.get("kind") == "code"
            and item.get("file") in targets
            and all(
                isinstance(item.get(key), str) and item[key].strip()
                for key in ("evidence", "requirement", "fix")
            )
            and item["evidence"] in evidence
            and item["requirement"] in request
        ],
    )


def qa_contract_diagnostic(
    orchestrator: AgentOrchestrator,
    role: str,
    backend: str,
    model: str | None,
    attempt: int,
    error: str,
    response: str,
) -> str:
    """Keep rejected provider output private and separate from the final QA report."""
    try:
        directory = orchestrator.ai_dir / "diagnostics"
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="qa-contract-",
            suffix=".json",
            dir=directory,
            delete=False,
        ) as diagnostic:
            json.dump(
                {
                    "role": role,
                    "backend": backend,
                    "model": model,
                    "attempt": attempt,
                    "error": error,
                    "response": response,
                },
                diagnostic,
                ensure_ascii=False,
            )
            return f"{error}; diagnostic: {diagnostic.name}"
    except OSError as failure:
        return f"{error}; could not save QA diagnostic: {failure}"


def render_qa_reports(
    qa_reports: Sequence[tuple[str, str, str]],
    sources: Mapping[str, Mapping[str, Any]],
) -> str:
    """Join worker sections; end each with who answered, when one was recorded."""
    sections = []
    for worker_id, level, report in qa_reports:
        section = f"## {worker_id} ({level})\n{report}"
        source = sources.get(worker_id)
        if source:
            answered = "/".join(
                part for part in (source["backend"], source["model"]) if part
            )
            if source.get("fallback"):
                local_note = (
                    " (local fallback)" if source.get("backend") == "ollama" else ""
                )
                section += (
                    f"\nFallback: route #{source.get('route_index', 0)}, "
                    f"{source.get('attempts', 1)} attempt(s){local_note}"
                )
            section += (
                f"\nAnswered by: {answered} "
                f"(configured route: {source['configured_route']})"
            )
        sections.append(section)
    return "\n\n".join(sections)
