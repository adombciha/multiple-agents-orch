"""Evidence-backed local-staff execution reliability weight review."""

from __future__ import annotations

import json
import math
from copy import deepcopy
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, cast

from orchestrator.core.types import (
    OrchestratorConfig,
    WeightAdjustmentItem,
    WeightAdjustmentResponse,
)
from orchestrator.staff import scoring

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator
    from orchestrator.roles.manager import ManagerAgent

WEIGHT_ADJUSTMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "adjustments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": ["rd", "qa"]},
                    "level": {"type": "string", "enum": ["senior", "middle", "junior"]},
                    "weight": {"type": "number", "minimum": 0.2, "maximum": 3.0},
                    "reason": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "evidence_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 32,
                        "uniqueItems": True,
                    },
                },
                "required": ["role", "level", "weight", "reason", "evidence_ids"],
                "additionalProperties": False,
            },
            "maxItems": 6,
        }
    },
    "required": ["adjustments"],
    "additionalProperties": False,
}


def _finite_number(value: Any) -> bool:
    try:
        return type(value) in {int, float} and math.isfinite(value)
    except OverflowError:
        return False


def _parse_weight_adjustments(response: str) -> list[WeightAdjustmentItem]:
    data = json.loads(response)
    if not isinstance(data, dict) or set(data) != {"adjustments"}:
        raise ValueError("Expected only an adjustments array")
    adjustments = data["adjustments"]
    if not isinstance(adjustments, list) or len(adjustments) > 6:
        raise ValueError("Expected at most six adjustments")
    seen = set()
    for item in adjustments:
        if not isinstance(item, dict) or set(item) != {
            "role",
            "level",
            "weight",
            "reason",
            "evidence_ids",
        }:
            raise ValueError(
                "Each adjustment requires role, level, weight, reason and evidence_ids"
            )
        role, level = item["role"], item["level"]
        if role not in ("rd", "qa") or level not in ("senior", "middle", "junior"):
            raise ValueError("Unknown staff role or level")
        if (role, level) in seen:
            raise ValueError("Duplicate staff role and level")
        seen.add((role, level))
        if not _finite_number(item["weight"]) or not (
            scoring.WEIGHT_MIN <= item["weight"] <= scoring.WEIGHT_MAX
        ):
            raise ValueError("Weight must be a finite number in the staff range")
        if (
            not isinstance(item["reason"], str)
            or not item["reason"].strip()
            or len(item["reason"]) > 2000
        ):
            raise ValueError("A nonempty reason is required")
        evidence_ids = item["evidence_ids"]
        if (
            not isinstance(evidence_ids, list)
            or not 1 <= len(evidence_ids) <= 32
            or any(not isinstance(value, str) or not value for value in evidence_ids)
            or len(set(evidence_ids)) != len(evidence_ids)
        ):
            raise ValueError("Unique evidence IDs are required")
    return cast(WeightAdjustmentResponse, data)["adjustments"]


def is_weight_adjustment_response(response: str) -> bool:
    try:
        _parse_weight_adjustments(response)
        return True
    except (TypeError, ValueError):
        return False


def write_weight_review_report(
    orchestrator: AgentOrchestrator, audit: dict[str, Any]
) -> None:
    from orchestrator.core.log import log_warning

    marker = f"<!-- worker-weight-review: {audit['run_id']} -->"
    try:
        path = orchestrator.final_report_path
        report = path.read_text(encoding="utf-8") if path.exists() else ""
        if marker in report:
            return
        detail = json.dumps(audit, indent=2, ensure_ascii=False, allow_nan=False)
        scoring._write_atomic(
            path,
            f"{report.rstrip()}\n\n{marker}\n## Staff Execution Reliability Review\n\n"
            "Backend completion is not a contract, test, task or quality verdict.\n\n"
            f"```json\n{detail}\n```\n",
        )
    except OSError as error:
        log_warning(f"Weight review is saved in config; report update failed: {error}")


def restore_weight_review_report(manager: ManagerAgent) -> bool:
    from orchestrator.backends.telemetry import current_run_id

    orchestrator = manager.orchestrator
    run_id = current_run_id(orchestrator)
    previous = orchestrator.config.get("last_worker_weight_review")
    if run_id and isinstance(previous, dict) and previous.get("run_id") == run_id:
        manager._write_weight_review_report(previous)
        return True
    return False


def _load_worker_weights(
    orchestrator: AgentOrchestrator,
) -> dict[str, dict[str, float]]:
    worker_weights = {
        role: {
            level: orchestrator.config.get("worker_weights", {})
            .get(role, {})
            .get(level, 1.0)
            for level in ("senior", "middle", "junior")
        }
        for role in ("rd", "qa")
    }
    if any(
        not _finite_number(value)
        or not scoring.WEIGHT_MIN <= value <= scoring.WEIGHT_MAX
        for weights in worker_weights.values()
        for value in weights.values()
    ):
        raise ValueError("Current staff weight is invalid")
    return worker_weights


def _weight_review_prompt(
    worker_weights: dict[str, dict[str, float]],
    max_delta: float,
    evidence: list[dict[str, Any]],
) -> str:
    return (
        "Review local staff execution reliability using only the supplied current-run evidence.\n"
        f"Current staff weights: {json.dumps(worker_weights)}\n"
        f"Maximum adjustment: {max_delta}\n"
        f"Current-run backend call evidence: {json.dumps(evidence)}\n"
        "This is a bounded sample of the latest eight eligible calls per staff role/level, "
        "not the complete run or a full performance history. "
        "completed means only that the backend returned, before response validation. "
        "It does not establish valid output, passing tests, task completion or output quality. "
        "Never infer quality from it. Internal backend retries may be aggregated. "
        "Do not attribute quota, discovery, cancellation or infrastructure errors to staff quality. "
        "Adjust only the matching rd/qa level supported by actual ollama evidence, "
        "with a nonempty execution-reliability reason and matching evidence_ids. "
        "Vendor scorecards must remain untouched. "
        "Return an empty adjustments array when evidence is insufficient."
    )


def _apply_weight_adjustments(
    config: OrchestratorConfig,
    adjustments: list[WeightAdjustmentItem],
    evidence: list[dict[str, Any]],
    max_delta: float,
) -> list[dict[str, Any]]:
    by_id = {item["id"]: item for item in evidence}
    changes = []
    for item in adjustments:
        role, level = item["role"], item["level"]
        cited = [by_id[value] for value in item["evidence_ids"]]
        if any(record["role"] != role or record["level"] != level for record in cited):
            raise ValueError("Evidence belongs to another staff role or level")
        current = config.get("worker_weights", {}).get(role, {}).get(level, 1.0)
        if (
            not _finite_number(current)
            or not scoring.WEIGHT_MIN <= current <= scoring.WEIGHT_MAX
        ):
            raise ValueError("Current staff weight is invalid")
        lower = max(scoring.WEIGHT_MIN, current - max_delta)
        upper = min(scoring.WEIGHT_MAX, current + max_delta)
        bounded = scoring.clamp(
            round(scoring.clamp(item["weight"], lower, upper), 3), lower, upper
        )
        if bounded > current and not any(record["completed"] for record in cited):
            raise ValueError("An increase requires a completed backend call")
        if bounded < current and not any(not record["completed"] for record in cited):
            raise ValueError("A decrease requires an eligible failed backend call")
        config.setdefault("worker_weights", {}).setdefault(role, {})[level] = bounded
        changes.append(
            {
                "role": role,
                "level": level,
                "original": current,
                "new": bounded,
                "reason": item["reason"].strip(),
                "evidence": cited,
            }
        )
    return changes


def review_worker_weights(manager: ManagerAgent, json_rules: str) -> None:
    """Apply one evidence-backed local-staff reliability review per run."""
    from orchestrator.backends.telemetry import current_run_id, worker_call_evidence
    from orchestrator.core.log import log_info, log_warning

    orchestrator = manager.orchestrator
    run_id = current_run_id(orchestrator)
    if run_id is None or manager._restore_weight_review_report():
        return
    evidence = worker_call_evidence(orchestrator)
    if not evidence:
        return
    max_delta = orchestrator.config.get("weight_adjustment_max_delta", 0.3)
    if not _finite_number(max_delta) or max_delta < 0:
        log_warning("Skipping weight review; maximum delta is invalid.")
        return
    try:
        worker_weights = _load_worker_weights(orchestrator)
    except (AttributeError, TypeError, ValueError) as error:
        log_warning(f"Skipping weight review; {error}")
        return
    prompt = _weight_review_prompt(worker_weights, max_delta, evidence)
    try:
        response = manager.call_manager(
            prompt,
            f"You are a Project Manager reviewing execution reliability only. {json_rules}",
            is_weight_adjustment_response,
            WEIGHT_ADJUSTMENT_SCHEMA,
        )
        adjustments = _parse_weight_adjustments(response)
        config = deepcopy(orchestrator.config)
        changes = _apply_weight_adjustments(config, adjustments, evidence, max_delta)
        audit = {
            "run_id": run_id,
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
            "adjustments": changes,
        }
        config["last_worker_weight_review"] = audit
        scoring._save_config(orchestrator, config)
    except Exception as error:  # noqa: BLE001 - optional review; logged, nothing committed
        log_warning(f"Skipping weight review; no adjustment was committed: {error}")
        return
    manager._write_weight_review_report(audit)
    log_info(
        f"Manager execution reliability review saved for {len(changes)} staff entries."
    )
