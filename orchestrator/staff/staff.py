"""Staff promotion records and report, see docs/designs/staff-promotion.md."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orchestrator.backends import ollama_client
from orchestrator.core import config
from orchestrator.memory import brain
from orchestrator.staff import scoring

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

FROM_ROLE = {
    "developer_middle": "developer_junior",
    "developer_senior": "developer_middle",
}
CONFIG_KEYS = scoring.ROUTING_KEYS + ("fixed_route_order",)
COMPLEXITIES = ("routine", "moderate", "complex")
MODEL_CHARS = 80
WINDOW = 20
_COUNT_KEYS = ("passed", "first_pass", "handoff")
_SELECT = (
    "SELECT id, ai_dir, role, model, from_role, config_before, config_after,"
    " applied_at, reverted_at FROM staff_promotions"
)
# The first task_result per (ai_dir, run_id, attempt, key): record_outcome may run
# more than once for one attempt.
_RESULTS_SQL = """SELECT e.ai_dir, e.run_id, e.attempt, e.key, e.detail, a.outcome,
    a.recorded_at FROM memory_events e
    LEFT JOIN attempts a
      ON a.ai_dir = e.ai_dir AND a.run_id = e.run_id AND a.attempt = e.attempt
    WHERE e.seq IN (
      SELECT MIN(seq) FROM memory_events WHERE event_type = 'task_result'
      GROUP BY ai_dir, run_id, attempt, key)
    ORDER BY e.seq"""


def snapshot(path: Path, role: str) -> dict[str, Any]:
    """`role`'s routing entries as the config file on disk has them now."""
    data = json.loads(path.read_text(encoding="utf-8"))
    values: dict[str, Any] = {
        key: data[key][role] if role in data.get(key, {}) else {"absent": True}
        for key in scoring.ROUTING_KEYS
    }
    values["fixed_route_order"] = role in data.get("fixed_route_order", [])
    values["present_keys"] = sorted(key for key in CONFIG_KEYS if key in data)
    return values


def promotion_values(
    orchestrator: AgentOrchestrator, role: str, model: str
) -> dict[str, Any]:
    """The snapshot-shaped values that staff `role` with the ollama `model`."""
    routes = orchestrator.config.get("role_model_routes", {}).get(role, [])
    return {
        "backends": "ollama",
        "role_model_backends": "ollama",
        "role_model_tiers": [model],
        "role_model_routes": [
            ["ollama", model],
            *(list(route) for route in routes if route[0] != "ollama"),
        ],
        "fixed_route_order": True,
        "present_keys": sorted(CONFIG_KEYS),
    }


def _select(
    orchestrator: AgentOrchestrator, clause: str, params: tuple[Any, ...] = ()
) -> list[tuple[Any, ...]]:
    # strict: an unreadable table must not look like "no promotions".
    return brain.read(orchestrator, f"{_SELECT} {clause}", params, strict=True)


def active_promotion(
    orchestrator: AgentOrchestrator, role: str
) -> tuple[Any, ...] | None:
    rows = _select(
        orchestrator,
        "WHERE ai_dir=? AND role=? AND reverted_at IS NULL",
        (str(orchestrator.ai_dir), role),
    )
    return rows[0] if rows else None


def promotion_list(orchestrator: AgentOrchestrator) -> list[tuple[Any, ...]]:
    return _select(orchestrator, "ORDER BY id DESC")


def promotion_by_id(
    orchestrator: AgentOrchestrator, promotion_id: int
) -> tuple[Any, ...] | None:
    rows = _select(orchestrator, "WHERE id=?", (promotion_id,))
    return rows[0] if rows else None


# -- results: the design's "計算規則" ---------------------------------------------


def _cut(model: Any) -> Any:
    return model[:MODEL_CHARS] if isinstance(model, str) else model


def _detail(raw: Any) -> dict[str, Any] | None:
    try:
        detail = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return detail if isinstance(detail, dict) else None


def _first_route(detail: dict[str, Any]) -> list[Any] | None:
    """A developer's `[role, backend, model, time]`, or None (unattributed)."""
    route = detail.get("first_route")
    if not isinstance(route, list) or len(route) != 4:
        return None
    role, backend, model, when = route
    if not all(isinstance(value, str) for value in (role, backend, model)):
        return None
    if isinstance(when, bool) or not isinstance(when, (int, float)):
        return None
    return route if role.startswith("developer_") else None


def _delivery_differs(result: dict[str, Any]) -> bool:
    """Cloud backends resolve model aliases, so only ollama compares the model."""
    first: tuple[Any, ...] = (result["first_role"], result["first_backend"])
    delivered: tuple[Any, ...] = (result["role"], result["backend"])
    if result["first_backend"] == result["backend"] == "ollama":
        first += (result["first_model"],)
        delivered += (result["model"],)
    return first != delivered


def _result(
    row: tuple[Any, ...], detail: dict[str, Any], route: list[Any]
) -> dict[str, Any]:
    ai_dir, run_id, attempt, key, _, outcome, _ = row
    first_role, first_backend, first_model, first_time = route
    result = {
        "ai_dir": ai_dir,
        "run_id": run_id,
        "attempt": attempt,
        "key": key,
        "outcome": outcome,
        "first_role": first_role,
        "first_backend": first_backend,
        "first_model": _cut(first_model),
        "first_time": float(first_time),
        "level": first_role.removeprefix("developer_"),
        "complexity": str(detail.get("complexity") or "unknown"),
        "role": detail.get("role"),
        "backend": detail.get("backend"),
        "model": _cut(detail.get("model")),
    }
    # No attempts row (outcome None): counted in n, never passed.
    passed = detail.get("status") == "completed" and outcome == "completed"
    handoff = bool(detail.get("escalated") or detail.get("firefighted")) or (
        result["backend"] is not None and _delivery_differs(result)
    )
    return {
        **result,
        "passed": passed,
        "handoff": handoff,
        "first_pass": passed and not detail.get("revisions") and not handoff,
        "fallback": first_backend != "ollama" and result["backend"] == "ollama",
    }


def load_results(orchestrator: AgentOrchestrator) -> tuple[list[dict[str, Any]], int]:
    """Attributed task results of all branches, and how many were unattributed."""
    results: list[dict[str, Any]] = []
    unattributed = 0
    for row in brain.read(orchestrator, _RESULTS_SQL, strict=True):
        detail = _detail(row[4])
        if detail is not None and detail.get("fix_task"):
            continue
        if detail is None or (route := _first_route(detail)) is None:
            unattributed += 1
            continue
        results.append(_result(row, detail, route))
    return results, unattributed


def _counts(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    items = list(rows)
    return {"n": len(items), **{key: sum(r[key] for r in items) for key in _COUNT_KEYS}}


def _ratio(num: int, den: int) -> str:
    return f"{num / den:.0%} ({num}/{den})" if den else f"— ({num}/{den})"


def _window_share(
    results: list[dict[str, Any]], window: set[tuple[Any, ...]]
) -> dict[str, Any]:
    rows = [r for r in results if (r["ai_dir"], r["run_id"], r["attempt"]) in window]
    passed = [r for r in rows if r["passed"]]
    staffed = sum(r["backend"] == "ollama" and not r["fallback"] for r in passed)
    return {
        "ratio": _ratio(staffed, len(passed)),
        "fallback": sum(r["fallback"] for r in rows),
    }


def share(
    orchestrator: AgentOrchestrator, results: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Staff share over the latest 1 and WINDOW attempts of all branches."""
    rows = brain.read(
        orchestrator,
        "SELECT ai_dir, run_id, attempt FROM attempts"
        " ORDER BY recorded_at DESC, rowid DESC LIMIT ?",
        (WINDOW,),
        strict=True,
    )
    return {
        "latest_1": _window_share(results, set(rows[:1])),
        "latest_20": _window_share(results, set(rows)),
    }


def groups(
    results: list[dict[str, Any]],
) -> dict[tuple[str, str, str, str], dict[str, int]]:
    """Counts by the first route's (level, backend, model, complexity)."""
    keyed: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for r in results:
        key = (r["level"], r["first_backend"], r["first_model"], r["complexity"])
        keyed.setdefault(key, []).append(r)
    return {key: _counts(rows) for key, rows in keyed.items()}


def _first_is(r: dict[str, Any], role: str, backend: str, model: str) -> bool:
    first = (r["first_role"], r["first_backend"], r["first_model"])
    return first == (role, backend, model)


def _thresholds(orchestrator: AgentOrchestrator) -> tuple[int, float, float]:
    cfg, defaults = orchestrator.config, config.DEFAULT_CONFIG
    return (
        int(
            cfg.get(
                "staff_promotion_min_tasks",
                defaults.get("staff_promotion_min_tasks", 10),
            )
        ),
        float(
            cfg.get(
                "staff_promotion_min_first_pass",
                defaults.get("staff_promotion_min_first_pass", 0.7),
            )
        ),
        float(
            cfg.get(
                "staff_promotion_max_handoff",
                defaults.get("staff_promotion_max_handoff", 0.2),
            )
        ),
    )


def _disk_backend(orchestrator: AgentOrchestrator, role: str) -> str:
    """`role`'s backend in config.json on disk; not get_backend (issue #152)."""
    data: dict[str, Any] = json.loads(
        orchestrator.config_path.read_text(encoding="utf-8")
    )
    configured: dict[str, str] = data.get("backends", {})
    if role in configured:
        return configured[role]
    if "developer" in configured:
        return configured["developer"]
    return config.DEFAULT_CONFIG.get("backends", {}).get(role, "ollama")


def _qualified(
    orchestrator: AgentOrchestrator, results: list[dict[str, Any]], lower: str
) -> list[tuple[str, dict[str, int]]]:
    """(model, counts) of the ollama models at `lower` that meet the thresholds."""
    min_tasks, min_first_pass, max_handoff = _thresholds(orchestrator)
    models = {
        r["first_model"]
        for r in results
        if r["first_role"] == lower and r["first_backend"] == "ollama"
    }
    found = []
    for model in sorted(models):
        counts = _counts(r for r in results if _first_is(r, lower, "ollama", model))
        n = counts["n"]
        if (
            n >= min_tasks
            and counts["first_pass"] / n >= min_first_pass
            and counts["handoff"] / n <= max_handoff
        ):
            found.append((model, counts))
    return found


def candidates(
    orchestrator: AgentOrchestrator, results: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Models ready for the next level, while that level is outsourced here."""
    found = []
    for role, lower in FROM_ROLE.items():
        qualified = _qualified(orchestrator, results, lower)
        if not qualified or _disk_backend(orchestrator, role) == "ollama":
            continue
        if active_promotion(orchestrator, role) is not None:
            continue
        for model, counts in qualified:
            at_role = (r for r in results if _first_is(r, role, "ollama", model))
            command = f"python3 orchestrator.py staff promote {role} --model {model}"
            found.append(
                {
                    "role": role,
                    "model": model,
                    "from_role": lower,
                    "counts": counts,
                    "at_role": _counts(at_role),
                    "command": command,
                }
            )
    return found


def _trial_columns(
    results: list[dict[str, Any]], here: str, row: tuple[Any, ...]
) -> dict[str, dict[str, dict[str, int]]]:
    _, _, role, model, from_role, _, _, applied, _ = row
    model = _cut(model)
    columns = {}
    for complexity in COMPLEXITIES:
        rows = [r for r in results if r["complexity"] == complexity]
        mine = [r for r in rows if r["ai_dir"] == here]
        columns[complexity] = {
            "after": _counts(
                r
                for r in mine
                if _first_is(r, role, "ollama", model) and r["first_time"] >= applied
            ),
            "self_before": _counts(
                r
                for r in rows
                if _first_is(r, from_role, "ollama", model)
                and r["first_time"] < applied
            ),
            "incumbent": _counts(
                r for r in mine if r["first_role"] == role and r["first_time"] < applied
            ),
        }
    return columns


def trials(
    orchestrator: AgentOrchestrator, results: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """This branch's active promotions, by complexity (unknown excluded)."""
    here = str(orchestrator.ai_dir)
    found = []
    for row in promotion_list(orchestrator):
        if row[1] != here or row[8] is not None:
            continue
        role, applied = row[2], row[7]
        fallback = sum(
            r["ai_dir"] == here
            and r["first_role"] == role
            and r["fallback"]
            and r["first_time"] >= applied
            for r in results
        )
        found.append(
            {
                "id": row[0],
                "role": role,
                "model": row[3],
                "from_role": row[4],
                "applied_at": applied,
                "columns": _trial_columns(results, here, row),
                "fallback": fallback,
            }
        )
    return found


# -- report ------------------------------------------------------------------------


def _cell(counts: dict[str, int]) -> str:
    n = counts["n"]
    return (
        f"passed {counts['passed']}/{n}, first pass {counts['first_pass']}/{n},"
        f" handoff {counts['handoff']}/{n}"
    )


def _baseline(counts: dict[str, int]) -> str:
    return _cell(counts) if counts["n"] else "no baseline"


def _share_section(
    orchestrator: AgentOrchestrator, results: list[dict[str, Any]]
) -> str:
    values = share(orchestrator, results)
    lines = ["Staff share (passed tasks delivered by Ollama, not as a fallback):"]
    for key, label in (("latest_1", "1 attempt"), ("latest_20", f"{WINDOW} attempts")):
        window = values[key]
        lines.append(
            f"  latest {label}: {window['ratio']},"
            f" fallback deliveries {window['fallback']}"
        )
    return "\n".join(lines)


def _results_section(results: list[dict[str, Any]]) -> str:
    lines = ["Results by first route (level backend model complexity):"]
    for key, counts in sorted(groups(results).items()):
        lines.append(f"  {' '.join(key)}: {_cell(counts)}")
    return "\n".join(lines)


def _candidates_section(
    orchestrator: AgentOrchestrator, results: list[dict[str, Any]]
) -> str:
    min_tasks, min_first_pass, max_handoff = _thresholds(orchestrator)
    lines = [
        f"Promotion candidates (n >= {min_tasks}, first pass >= {min_first_pass:.0%},"
        f" handoff <= {max_handoff:.0%}):"
    ]
    found = candidates(orchestrator, results)
    if not found:
        lines.append("  No promotion candidates.")
    for candidate in found:
        lines += [
            f"  {candidate['model']} at {candidate['from_role']}:"
            f" {_cell(candidate['counts'])}",
            f"    already at {candidate['role']}: {_cell(candidate['at_role'])}",
            f"    {candidate['command']}",
        ]
    return "\n".join(lines)


def _trial_lines(
    orchestrator: AgentOrchestrator, trial: dict[str, Any], check_installed: bool
) -> list[str]:
    min_tasks = _thresholds(orchestrator)[0]
    model = trial["model"]
    lines = [
        f"Trial of promotion #{trial['id']}: {trial['role']} {model}"
        f" (from {trial['from_role']}):"
        " do not change this role with set-backend; use staff revert"
    ]
    for complexity, column in trial["columns"].items():
        after, n = _cell(column["after"]), column["after"]["n"]
        if n < min_tasks:
            after += f" insufficient sample ({n}/{min_tasks})"
        lines.append(
            f"  {complexity}: after {after};"
            f" self before {_baseline(column['self_before'])};"
            f" incumbent {_baseline(column['incumbent'])}"
        )
    lines.append(f"  fallback deliveries since promotion: {trial['fallback']}")
    if check_installed and model not in ollama_client.discover_ollama_chat_models(
        orchestrator, force_refresh=False, only=[model]
    ):
        lines.append(
            f"  {model} is no longer installed in Ollama (or Ollama is unreachable)."
        )
    return lines


def _trials_section(
    orchestrator: AgentOrchestrator,
    results: list[dict[str, Any]],
    check_installed: bool,
) -> str:
    found = trials(orchestrator, results)
    if not found:
        return "No active promotion trials."
    lines = []
    for trial in found:
        lines += _trial_lines(orchestrator, trial, check_installed)
    return "\n".join(lines)


def _when(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).isoformat(timespec="seconds")


def _promotions_section(orchestrator: AgentOrchestrator) -> str:
    rows = promotion_list(orchestrator)
    if not rows:
        return "No staff promotions recorded."
    lines = []
    for row_id, ai_dir, role, model, _, _, _, applied_at, reverted_at in rows:
        status = "active" if reverted_at is None else f"reverted {_when(reverted_at)}"
        lines.append(f"#{row_id} {ai_dir} {role} {model} {_when(applied_at)} {status}")
    return "\n".join(lines)


def render_report(
    orchestrator: AgentOrchestrator, check_installed: bool = False
) -> str:
    """The `staff report` text. Reads brain.db; Ollama only when check_installed."""
    results, unattributed = load_results(orchestrator)
    if results:
        sections = [
            _share_section(orchestrator, results),
            _results_section(results),
            _candidates_section(orchestrator, results),
        ]
    else:
        sections = ["No task results recorded yet."]
    sections += [
        _trials_section(orchestrator, results, check_installed),
        _promotions_section(orchestrator),
        f"Unattributed task results: {unattributed}",
    ]
    return "\n\n".join(sections)
