from __future__ import annotations

import json
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.core.errors import ResponseContractError

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator


def _token_count(
    model: str | None, messages: list[dict[str, str]]
) -> tuple[int | None, str]:
    try:
        from litellm import token_counter
    except ImportError:
        return None, "litellm_unavailable"

    try:
        return int(token_counter(model=model or "unknown", messages=messages)), "exact"
    except Exception:  # noqa: BLE001 - litellm raises arbitrary errors; recorded as unsupported
        return None, "unsupported_model"


def _error_category(error: BaseException | None) -> str | None:
    if error is None:
        return None
    from orchestrator.backends.cloud_routing import ModelDiscoveryError
    from orchestrator.backends.vendor_quota import quota_exhausted

    if isinstance(error, ModelDiscoveryError):
        return "discovery"
    if isinstance(error, ResponseContractError):
        return "contract"
    if isinstance(error, Exception) and quota_exhausted(error):
        return "quota"
    text = str(error).lower()
    if "cancel" in type(error).__name__.lower() or "cancel" in text:
        return "cancelled"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "contract" in text or "json" in text or "file block" in text:
        return "contract"
    return type(error).__name__


def _usage_path(orchestrator: AgentOrchestrator) -> Path:
    return orchestrator.ai_dir / orchestrator.config.get(
        "llm_usage_log", "llm_usage.jsonl"
    )


def current_run_id(orchestrator: AgentOrchestrator) -> str | None:
    value = orchestrator.state.get("run_id")
    if not isinstance(value, str):
        return None
    try:
        identity = uuid.UUID(value)
    except ValueError:
        return None
    return value if identity.version == 4 and identity.hex == value else None


def _worker_evidence_item(
    record: dict[str, Any],
    number: int,
    run_id: str,
    roles: dict[str, tuple[str, str]],
) -> tuple[tuple[str, str], dict[str, Any]] | None:
    source_role = record.get("role")
    category = record.get("error_category")
    if (
        record.get("run_id") != run_id
        or record.get("backend") != "ollama"
        or not isinstance(source_role, str)
        or source_role not in roles
        or type(record.get("success")) is not bool
        or (category is not None and not isinstance(category, str))
    ):
        return None
    if record["success"] and category is not None:
        return None
    if not record["success"] and category not in {"timeout", "contract"}:
        # Quota, cancellation and unknown infrastructure failures are not staff evidence.
        return None
    role, level = roles[source_role]
    return (
        (role, level),
        {
            "id": f"call:{number}",
            "run_id": run_id,
            "source": "backend_call",
            "source_role": source_role,
            "role": role,
            "level": level,
            "backend": "ollama",
            "completed": record["success"],
            "error_category": category,
        },
    )


def worker_call_evidence(orchestrator: AgentOrchestrator) -> list[dict[str, Any]]:
    """Return current-run local call completions, not output-quality verdicts."""
    run_id = current_run_id(orchestrator)
    if run_id is None:
        return []
    roles = {
        f"{prefix}_{level}": (role, level)
        for prefix, role in (("developer", "rd"), ("qa", "qa"))
        for level in ("senior", "middle", "junior")
    }
    recent: defaultdict[tuple[str, str], deque[dict[str, Any]]] = defaultdict(
        lambda: deque(maxlen=8)
    )
    try:
        with _usage_path(orchestrator).open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                record = json.loads(line)
                if not isinstance(record, dict):
                    return []
                parsed = _worker_evidence_item(record, number, run_id, roles)
                if parsed is not None:
                    recent[parsed[0]].append(parsed[1])
    except (OSError, UnicodeError, ValueError):
        return []
    return [item for key in sorted(recent) for item in recent[key]]


def _resolve_usage_tokens(
    model: str | None,
    prompt: str,
    system_prompt: str | None,
    output: str | None,
    provider_usage: dict[str, Any] | None,
) -> tuple[int | None, int | None, int | None, str]:
    messages: list[dict[str, str]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": prompt})
    input_tokens, token_status = _token_count(model, messages)
    output_tokens = None
    if output is not None:
        output_tokens, output_status = _token_count(
            model, [{"role": "assistant", "content": output}]
        )
        if token_status == "exact" and output_status != "exact":
            token_status = output_status
    if isinstance(provider_usage, dict):
        input_tokens = provider_usage.get(
            "prompt_tokens", provider_usage.get("input_tokens", input_tokens)
        )
        output_tokens = provider_usage.get(
            "completion_tokens", provider_usage.get("output_tokens", output_tokens)
        )
        token_status = "provider"
    total_tokens = (
        (input_tokens or 0) + (output_tokens or 0)
        if input_tokens is not None or output_tokens is not None
        else None
    )
    return input_tokens, output_tokens, total_tokens, token_status


def record_call(
    orchestrator: AgentOrchestrator,
    *,
    role: str,
    backend: str,
    model: str | None,
    prompt: str,
    system_prompt: str | None,
    output: str | None,
    elapsed_seconds: float,
    image_count: int = 0,
    error: BaseException | None = None,
    provider_usage: dict[str, Any] | None = None,
    attempts: int = 1,
) -> None:
    if not orchestrator.config.get("telemetry_enabled", True):
        return

    input_tokens, output_tokens, total_tokens, token_status = _resolve_usage_tokens(
        model, prompt, system_prompt, output, provider_usage
    )
    record = {
        "run_id": current_run_id(orchestrator),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "role": role,
        "backend": backend,
        "model": model,
        "success": error is None,
        "error_category": _error_category(error),
        "attempts": max(1, int(attempts)),
        "elapsed_ms": round(elapsed_seconds * 1000, 1),
        "input_characters": len(prompt) + len(system_prompt or ""),
        "output_characters": len(output or ""),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "token_status": token_status,
        "image_count": image_count,
    }
    path = _usage_path(orchestrator)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            )
    except OSError:
        # Telemetry must never change workflow behavior.
        return


def _usage_records(
    orchestrator: AgentOrchestrator, *, every_run: bool = False
) -> tuple[list[dict[str, Any]], int]:
    """Readable usage records of the current run (every record when the state has no valid run ID or every_run is set) and the number of unreadable lines."""
    try:
        # Undecodable bytes become U+FFFD so one bad line cannot sink the whole log.
        text = _usage_path(orchestrator).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], 0

    run_id = None if every_run else current_run_id(orchestrator)
    records: list[dict[str, Any]] = []
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not isinstance(record, dict):
            skipped += 1
            continue
        if run_id is None or record.get("run_id") == run_id:
            records.append(record)
    return records, skipped


def summary_markdown(orchestrator: AgentOrchestrator) -> str:
    records, skipped = _usage_records(orchestrator)
    if not records:
        return ""

    by_model: defaultdict[str, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "failed": 0, "input": 0, "output": 0, "total": 0}
    )
    for record in records:
        item = by_model[record.get("model") or "unknown"]
        item["calls"] += 1
        item["failed"] += int(not record.get("success", False))
        item["input"] += record.get("input_tokens") or 0
        item["output"] += record.get("output_tokens") or 0
        item["total"] += record.get("total_tokens") or 0

    lines = [
        "## LiteLLM Token Usage",
        "",
        f"- Calls: {len(records)}",
        *([f"- Skipped {skipped} unreadable usage log line(s)."] if skipped else []),
        "- Prompt/output content is stored only in the local brain-training.db.",
        "",
        "| Model | Calls | Failed | Input tokens | Output tokens | Total tokens |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for model, item in sorted(by_model.items()):
        lines.append(
            f"| `{model}` | {item['calls']} | {item['failed']} | {item['input']} | {item['output']} | {item['total']} |"
        )
    return "\n".join(lines)
