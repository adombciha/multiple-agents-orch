"""Local Ollama context budget estimation, safe compaction, and preflight checks (#59)."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from orchestrator.core import log

if TYPE_CHECKING:
    from orchestrator.core.state import AgentOrchestrator

_TRUNCATED_MARKER = "\n[TRUNCATED: excerpt only; omitted content is not verified.]\n"
_REFERENCE_BLOCK_RE = re.compile(
    r"<!-- REFERENCE-ONLY:START.*?-->.*?<!-- REFERENCE-ONLY:END -->", re.DOTALL
)
_REF_DOC_RE = re.compile(r"^## (.+\.md)$", re.MULTILINE)
_DIFF_SPLIT_RE = re.compile(r"(?m)^(?=diff --git )")
_QUOTED_DIFF_B_RE = re.compile(r' ("b/(?:\\.|[^"\\])*")$')
_SAME_DIFF_PATH_RE = re.compile(r"^diff --git a/(.+) b/\1$")
_UNQUOTED_DIFF_B_RE = re.compile(r" b/(.+)$")
_ROLE_MEMORY_RESERVE_TOKENS = 700
_TEST_MARKERS = ("test_", "tests/", "spec.")
_SPECIALIST_PATH_HINTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "uiux": (
        (
            ".html",
            ".css",
            ".scss",
            ".js",
            ".jsx",
            ".ts",
            ".tsx",
            ".vue",
            ".svelte",
            ".qml",
            ".ui",
        ),
        (
            "ui",
            "ux",
            "gui",
            "view",
            "template",
            "static",
            "web",
            "page",
            "layout",
            "style",
            "component",
            "frontend",
            "dialog",
            "widget",
        ),
    ),
    "uiux_visual_review": (
        (
            ".html",
            ".css",
            ".scss",
            ".js",
            ".jsx",
            ".ts",
            ".tsx",
            ".vue",
            ".svelte",
            ".qml",
            ".ui",
        ),
        (
            "ui",
            "ux",
            "gui",
            "view",
            "template",
            "static",
            "web",
            "page",
            "layout",
            "style",
            "component",
            "frontend",
            "dialog",
            "widget",
        ),
    ),
    "security": (
        (),
        (
            "auth",
            "login",
            "token",
            "secret",
            "crypto",
            "perm",
            "policy",
            "guard",
            "sql",
            "api",
            "http",
            "config",
        ),
    ),
    "devops": (
        (),
        (
            "docker",
            "ci",
            "github",
            "deploy",
            "script",
            "makefile",
            "pyproject",
            "requirements",
            "health",
            "metric",
            "log",
        ),
    ),
    "sre": (
        (),
        (
            "docker",
            "ci",
            "github",
            "deploy",
            "script",
            "makefile",
            "pyproject",
            "requirements",
            "health",
            "metric",
            "log",
        ),
    ),
    "integration": (
        (),
        ("client", "adapter", "api", "sdk", "protocol", "router", "endpoint", "config"),
    ),
    "fae": (
        (),
        ("client", "adapter", "api", "sdk", "protocol", "router", "endpoint", "config"),
    ),
}
_APPROVAL_KEEP_KEYS = (
    "approval_id",
    "decision",
    "source",
    "request_sha256",
    "plan_sha256",
    "recorded_at",
    "approved_at",
    "implementation_start",
    "acceptance_criteria",
)
_BASELINE_KEEP_KEYS = (
    "workspace",
    "fingerprint",
    "pre_existing_changes",
    "pre_existing_changes_known",
)


def estimate_ollama_tokens(*texts: str | None) -> int:
    """Match ollama_client.ollama_request_options token estimation."""
    total_bytes = sum(len(text.encode("utf-8")) for text in texts if text)
    return (total_bytes + 2) // 3 + 512


def ollama_context_budget(
    orchestrator: AgentOrchestrator, model: str | None = None
) -> int:
    """Host Ollama context budget, bounded by the cached model context_length."""
    budget = int(orchestrator.config.get("ollama_num_ctx", 32768))
    if not model or model == "auto":
        return budget
    from orchestrator.backends import ollama_client

    catalog = getattr(orchestrator, "_ollama_chat_models_cache", None)
    if not catalog or len(catalog) < 3 or not isinstance(catalog[2], Mapping):
        return budget
    metadata: Any = next(
        (
            v
            for n, v in catalog[2].items()
            if ollama_client._ollama_model_matches(model, {n})
        ),
        {},
    )
    context_length = (
        metadata.get("context_length") if isinstance(metadata, Mapping) else None
    )
    if (
        isinstance(context_length, int)
        and not isinstance(context_length, bool)
        and context_length > 0
    ):
        return min(budget, context_length)
    return budget


def ollama_target_input_tokens(
    orchestrator: AgentOrchestrator, model: str | None = None
) -> int:
    """Target input token budget leaving room for Ollama output generation."""
    budget = ollama_context_budget(orchestrator, model)
    if budget <= 512:
        return budget
    output = max(0, int(orchestrator.config.get("ollama_num_predict", 8192)))
    reserve = min(output, max(512, budget // 4), budget // 2)
    return max(512, budget - reserve)


def ollama_input_byte_budget(
    orchestrator: AgentOrchestrator,
    *,
    reserved_bytes: int = 0,
    model: str | None = None,
) -> int:
    """Convert target input tokens to UTF-8 bytes after subtracting reserved bytes."""
    target = ollama_target_input_tokens(orchestrator, model)
    total = max(0, (target - 512) * 3 - 2)
    return max(0, total - max(0, reserved_bytes))


def is_ollama_first_role(orchestrator: AgentOrchestrator, role: str) -> bool:
    """True when `role` is configured to try Ollama first (honoring task override)."""
    if role.startswith("developer_"):
        task_id = orchestrator.state.get("active_task_id")
        override = (
            orchestrator.state.get("task_backend_overrides", {}).get(task_id)
            if task_id
            else None
        )
        if override:
            return bool(override == "ollama")
    from orchestrator.backends import model_calls

    routes = model_calls.configured_role_routes(orchestrator, role)
    return bool(routes) and routes[0][0] == "ollama"


def _bound_utf8(text: str, limit: int) -> str:
    """Truncate text cleanly at UTF-8 boundaries, keeping head and tail."""
    if limit <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    marker_bytes = _TRUNCATED_MARKER.encode("utf-8")
    if limit <= len(marker_bytes) + 16:
        return encoded[:limit].decode("utf-8", errors="ignore")
    available = limit - len(marker_bytes)
    head = available * 2 // 3
    tail = available - head
    suffix = (
        encoded[len(encoded) - tail :].decode("utf-8", errors="ignore")
        if tail > 0
        else ""
    )
    return encoded[:head].decode("utf-8", errors="ignore") + _TRUNCATED_MARKER + suffix


def _strip_reference_blocks(text: str, *, full_path: str = "request.md") -> str:
    """Replace REFERENCE-ONLY markdown blocks with a compact pointer note."""
    if not _REFERENCE_BLOCK_RE.search(text):
        return text

    def _replace(match: re.Match[str]) -> str:
        docs = ", ".join(_REF_DOC_RE.findall(match.group(0))) or "none listed"
        return (
            "[REFERENCE-ONLY context omitted to fit local Ollama context budget; "
            f"referenced docs: {docs}; full text remains in {full_path}.]"
        )

    return _REFERENCE_BLOCK_RE.sub(_replace, text)


def _compact_approval_evidence(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow compacted copy of approval evidence without mutating state."""
    compacted = dict(evidence)
    record = evidence.get("record")
    if not isinstance(record, Mapping):
        return compacted
    slim: dict[str, Any] = {k: record[k] for k in _APPROVAL_KEEP_KEYS if k in record}
    baseline = record.get("baseline")
    if isinstance(baseline, Mapping):
        slim_base: dict[str, Any] = {
            k: baseline[k] for k in _BASELINE_KEEP_KEYS if k in baseline
        }
        file_baseline = baseline.get("file_baseline")
        if isinstance(file_baseline, Mapping):
            slim_base["file_baseline_count"] = len(file_baseline)
        slim["baseline"] = slim_base
    target_files = record.get("target_files")
    if isinstance(target_files, list):
        if len(target_files) > 20:
            slim["target_files"] = target_files[:20]
            slim["target_file_count"] = len(target_files)
        else:
            slim["target_files"] = target_files
    compacted["record"] = slim
    return compacted


def _parse_diff_path(header: str) -> str:
    """Extract the target path from a `diff --git` header (quoted or spaced)."""
    quoted = _QUOTED_DIFF_B_RE.search(header)
    if quoted:
        inner = quoted.group(1)[1:-1]
        decoded = codecs.escape_decode(inner.encode("utf-8"))[0]
        raw = decoded if isinstance(decoded, bytes) else decoded.encode("utf-8")
        return raw.decode("utf-8", errors="replace").removeprefix("b/")
    same = _SAME_DIFF_PATH_RE.match(header)
    if same:
        return same.group(1)
    unquoted = _UNQUOTED_DIFF_B_RE.search(header)
    return unquoted.group(1) if unquoted else ""


def _parse_diff_sections(diff_text: str) -> list[tuple[str, str]]:
    """Split a unified git diff into (path, section_text) pairs."""
    if not diff_text.startswith("diff --git ") and "\ndiff --git " not in diff_text:
        return [("", diff_text)]
    sections: list[tuple[str, str]] = []
    for chunk in _DIFF_SPLIT_RE.split(diff_text):
        if not chunk:
            continue
        header = chunk.split("\n", 1)[0]
        sections.append((_parse_diff_path(header), chunk))
    return sections


def _path_tier(role: str, path: str) -> int:
    lower = path.lower()
    if any(marker in lower for marker in _TEST_MARKERS):
        return 2
    hints = _SPECIALIST_PATH_HINTS.get(role)
    if hints:
        suffixes, keywords = hints
        if lower.endswith(suffixes) or any(word in lower for word in keywords):
            return 0
    return 1


def _compact_diff_text(role: str, diff_text: str, byte_budget: int) -> str:
    """Keep a full changed-file list and prioritize diffs matching the specialist role."""
    if len(diff_text.encode("utf-8")) <= byte_budget:
        return diff_text
    sections = _parse_diff_sections(diff_text)
    summary_lines = [f"Changed files ({len(sections)} total):"]
    for path, chunk in sections:
        adds = sum(
            1
            for ln in chunk.splitlines()
            if ln.startswith("+") and not ln.startswith("+++")
        )
        dels = sum(
            1
            for ln in chunk.splitlines()
            if ln.startswith("-") and not ln.startswith("---")
        )
        summary_lines.append(f"- {path or 'diff'} (+{adds}/-{dels} lines)")
    header = "\n".join(summary_lines) + "\n\n"
    ordered = sorted(
        enumerate(sections), key=lambda item: (_path_tier(role, item[1][0]), item[0])
    )
    parts = [header]
    used = len(header.encode("utf-8"))
    omitted = 0
    for pos, (_, (__, chunk)) in enumerate(ordered):
        remaining = byte_budget - used - 160
        if remaining <= 64:
            omitted += 1
            continue
        chunk_bytes = len(chunk.encode("utf-8"))
        if chunk_bytes <= remaining:
            parts.append(chunk)
            used += chunk_bytes
        else:
            left = len(ordered) - pos
            cap = remaining // 2 if left > 1 else remaining
            excerpt = _bound_utf8(chunk, max(cap, 256))
            parts.append(excerpt)
            used += len(excerpt.encode("utf-8"))
    if omitted:
        parts.append(
            f"\n[TRUNCATED: {omitted} more file diff(s) omitted to fit local Ollama "
            "context budget; full diff remains in the task workspace.]\n"
        )
    return _bound_utf8("".join(parts), byte_budget)


def _compact_marked_section(
    text: str, start: str, end: str | None, transform: Callable[[str], str]
) -> str:
    idx = text.find(start)
    if idx < 0:
        return text
    body_start = idx + len(start)
    body_end = text.find(end, body_start) if end else len(text)
    if body_end < 0:
        body_end = len(text)
    return text[:body_start] + transform(text[body_start:body_end]) + text[body_end:]


def _compact_context_text(
    role: str, context: str, byte_budget: int, *, request_path: str
) -> str:
    text = _strip_reference_blocks(context, full_path=request_path)
    marker = "Owner Approval Evidence:\n"
    idx = text.find(marker)
    if idx >= 0:
        line_start = idx + len(marker)
        line_end = text.find("\n", line_start)
        raw_line = text[line_start:] if line_end < 0 else text[line_start:line_end]
        if len(raw_line.encode("utf-8")) > 1500:
            try:
                parsed = json.loads(raw_line)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, Mapping):
                slim = json.dumps(
                    _compact_approval_evidence(parsed), ensure_ascii=False
                )
                tail = "" if line_end < 0 else text[line_end:]
                text = text[:line_start] + slim + tail
    tracked_start = "Task Git Diff (since shared baseline):\n"
    tracked_end = "\n\nGit Status (includes untracked files):\n"
    untracked_start = "Untracked File Diffs:\n"
    untracked_end = "\n\nTarget branch changes since shared baseline"
    diff_budget = max(1024, byte_budget // 2)
    t_body = _section_slice(text, tracked_start, tracked_end)
    u_body = _section_slice(text, untracked_start, untracked_end)
    t_len = len(t_body.encode("utf-8")) if t_body else 0
    u_len = len(u_body.encode("utf-8")) if u_body and u_body.strip() != "None" else 0
    if t_len and u_len:
        total_d = t_len + u_len
        t_budget = max(512, diff_budget * t_len // total_d)
        u_budget = max(512, diff_budget - t_budget)
    else:
        t_budget = u_budget = diff_budget
    text = _compact_marked_section(
        text,
        tracked_start,
        tracked_end,
        lambda b: _compact_diff_text(role, b, t_budget),
    )
    if u_len:
        text = _compact_marked_section(
            text,
            untracked_start,
            untracked_end,
            lambda b: _compact_diff_text(role, b, u_budget),
        )
    return text


def _section_slice(text: str, start: str, end: str) -> str:
    idx = text.find(start)
    if idx < 0:
        return ""
    body_start = idx + len(start)
    body_end = text.find(end, body_start)
    return text[body_start:] if body_end < 0 else text[body_start:body_end]


def _allocate_budgets(sizes: Sequence[int], total: int) -> list[int]:
    """Distribute `total` bytes with (0.25, 0.25, 0.50) weights, recycling slack."""
    weights = (0.25, 0.25, 0.50)
    quotas = [int(total * w) for w in weights]
    quotas[-1] += total - sum(quotas)
    slack = sum(max(0, q - s) for q, s in zip(quotas, sizes, strict=True))
    limits = [min(q, s) for q, s in zip(quotas, sizes, strict=True)]
    over = [i for i, (q, s) in enumerate(zip(quotas, sizes, strict=True)) if s > q]
    for i in over:
        extra = slack // len(over) if over else 0
        grant = min(sizes[i] - limits[i], extra)
        limits[i] += grant
        slack -= grant
    for i in over:
        grant = min(sizes[i] - limits[i], slack)
        limits[i] += grant
        slack -= grant
    return limits


def compact_specialist_inputs(
    orchestrator: AgentOrchestrator,
    role: str,
    requirements: str,
    plan: str,
    context: str,
    *,
    system_prompt: str = "",
) -> tuple[str, str, str]:
    """Compact oversized specialist inputs for local-first roles; leave others intact."""
    budget = ollama_context_budget(orchestrator)
    if not is_ollama_first_role(orchestrator, role) or budget <= 512:
        return requirements, plan, context
    total_max = max(0, (ollama_target_input_tokens(orchestrator) - 512) * 3 - 2)
    reserved = len(system_prompt.encode("utf-8")) + min(2600, max(600, total_max // 5))
    byte_budget = ollama_input_byte_budget(orchestrator, reserved_bytes=reserved)
    orig_bytes = sum(len(x.encode("utf-8")) for x in (requirements, plan, context))
    if orig_bytes <= byte_budget:
        return requirements, plan, context
    req_path = str(orchestrator.request_path)
    req = _strip_reference_blocks(requirements, full_path=req_path)
    pln = _strip_reference_blocks(plan, full_path=req_path)
    ctx = _compact_context_text(role, context, byte_budget, request_path=req_path)
    sizes = [len(x.encode("utf-8")) for x in (req, pln, ctx)]
    if sum(sizes) > byte_budget:
        req_lim, pln_lim, ctx_lim = _allocate_budgets(sizes, byte_budget)
        req, pln, ctx = (
            _bound_utf8(req, req_lim),
            _bound_utf8(pln, pln_lim),
            _bound_utf8(ctx, ctx_lim),
        )
    before = estimate_ollama_tokens(system_prompt, requirements, plan, context)
    after = estimate_ollama_tokens(system_prompt, req, pln, ctx)
    if after >= budget:
        return requirements, plan, context
    log.log_info(
        f"Compacted {role} input for local Ollama budget: ~{before} -> ~{after} tokens (budget {budget})."
    )
    return req, pln, ctx


def should_split_multi_file_task(
    orchestrator: AgentOrchestrator,
    task: Mapping[str, Any],
    target_files: Sequence[str],
    section_base: Path,
) -> bool:
    """Decide whether a multi-file task should split into file-scoped subtasks."""
    is_fix = str(task.get("id", "")).startswith("FIX-")
    all_existing = all((section_base / path).is_file() for path in target_files)
    has_existing = any((section_base / path).is_file() for path in target_files)
    total_target_bytes = sum(
        (section_base / path).stat().st_size
        for path in target_files
        if (section_base / path).is_file()
    )
    if is_fix or (has_existing and not all_existing) or total_target_bytes > 40_000:
        return True
    level = str(task.get("rd_level", task.get("assignee_level", "senior")))
    base_role = f"developer_{level}"
    promotions = orchestrator.state.get("task_developer_promotions", {}).get(
        str(task.get("id", "")), {}
    )
    effective_role = str(promotions.get(base_role, base_role))
    if not is_ollama_first_role(orchestrator, effective_role):
        return False
    desc_bytes = len(
        str(task.get("implementation_scope") or task.get("description") or "").encode(
            "utf-8"
        )
    )
    raw_req = (
        orchestrator.request_path.read_text(encoding="utf-8")
        if orchestrator.request_path.exists()
        else ""
    )
    non_ref_req = len(_strip_reference_blocks(raw_req).encode("utf-8"))
    feedback_est = 6000 if int(orchestrator.state.get("code_revisions", 0)) > 0 else 0
    unavoidable = (
        total_target_bytes + desc_bytes + min(non_ref_req, 4000) + feedback_est + 4096
    )
    return (unavoidable + 2) // 3 + 512 > ollama_target_input_tokens(orchestrator)


class _DevParts(TypedDict):
    header: str
    request_text: str
    approval_evidence: Mapping[str, Any]
    approval_rules: str
    current_files: Sequence[str]
    format_instructions: str
    last_error_block: str
    feedback_block: str


def _assemble_dev_prompt(p: _DevParts) -> str:
    prompt = (
        p["header"]
        + "\nOriginal request (authoritative over derived task/review instructions):\n"
        + p["request_text"]
        + "\nCurrent owner approval evidence: "
        + json.dumps(p["approval_evidence"], ensure_ascii=False)
        + p["approval_rules"]
    )
    if p["current_files"]:
        prompt += (
            "\nCurrent target file contents:\n" + "\n\n".join(p["current_files"]) + "\n"
        )
    return (
        prompt + p["format_instructions"] + p["last_error_block"] + p["feedback_block"]
    )


def _compact_dev_parts(
    parts: _DevParts, sys_prompt: str, req_path: str, budget: int, target: int
) -> str:
    p: _DevParts = {
        **parts,
        "request_text": _strip_reference_blocks(
            parts["request_text"], full_path=req_path
        ),
        "approval_evidence": _compact_approval_evidence(parts["approval_evidence"]),
        "current_files": list(parts["current_files"]),
    }
    goal = max(512, target - _ROLE_MEMORY_RESERVE_TOKENS)
    candidate = _assemble_dev_prompt(p)
    est = estimate_ollama_tokens(sys_prompt, candidate)
    if est > goal and len(p["request_text"].encode("utf-8")) > 2000:
        excess = max(0, (est - goal) * 3)
        p["request_text"] = _bound_utf8(
            p["request_text"],
            max(2000, len(p["request_text"].encode("utf-8")) - excess),
        )
        candidate = _assemble_dev_prompt(p)
        est = estimate_ollama_tokens(sys_prompt, candidate)
    if est > goal:
        files = list(p["current_files"])
        for i, item in enumerate(files):
            if item.startswith("[READ_ONLY_REFERENCE:"):
                excess = max(0, (est - goal) * 3)
                files[i] = _bound_utf8(
                    item, max(1024, len(item.encode("utf-8")) - excess)
                )
                p["current_files"] = files
                candidate = _assemble_dev_prompt(p)
                est = estimate_ollama_tokens(sys_prompt, candidate)
    if (
        est >= budget - _ROLE_MEMORY_RESERVE_TOKENS
        and len(p["feedback_block"].encode("utf-8")) > 2000
    ):
        p["feedback_block"] = _bound_utf8(p["feedback_block"], 2000)
        candidate = _assemble_dev_prompt(p)
    return candidate


def build_developer_prompt(
    orchestrator: AgentOrchestrator,
    role: str,
    *,
    header: str,
    request_text: str,
    approval_evidence: Mapping[str, Any],
    approval_rules: str,
    current_files: Sequence[str],
    format_instructions: str,
    last_error_block: str,
    feedback_block: str,
    system_prompt: str,
) -> str:
    """Build Developer prompt, safely compacting only non-target context for Ollama."""
    parts: _DevParts = {
        "header": header,
        "request_text": request_text,
        "approval_evidence": approval_evidence,
        "approval_rules": approval_rules,
        "current_files": current_files,
        "format_instructions": format_instructions,
        "last_error_block": last_error_block,
        "feedback_block": feedback_block,
    }
    full_prompt = _assemble_dev_prompt(parts)
    budget = ollama_context_budget(orchestrator)
    target = ollama_target_input_tokens(orchestrator)
    before = estimate_ollama_tokens(system_prompt, full_prompt)
    if (
        not is_ollama_first_role(orchestrator, role)
        or budget <= 512
        or before + _ROLE_MEMORY_RESERVE_TOKENS <= target
    ):
        return full_prompt
    candidate = _compact_dev_parts(
        parts, system_prompt, str(orchestrator.request_path), budget, target
    )
    after = estimate_ollama_tokens(system_prompt, candidate)
    if after >= budget:
        return full_prompt
    log.log_info(
        f"Compacted {role} prompt for local Ollama budget: ~{before} -> ~{after} tokens (budget {budget})."
    )
    return candidate


def preflight_ollama_context(
    orchestrator: AgentOrchestrator,
    backend: str,
    model: str | None,
    prompt: str,
    system_prompt: str | None,
) -> tuple[int, int, str] | None:
    """Return (estimated_tokens, budget, message) when Ollama input cannot fit."""
    if backend != "ollama":
        return None
    budget = ollama_context_budget(orchestrator, model)
    if budget <= 0:
        return None
    estimated = estimate_ollama_tokens(system_prompt, prompt)
    if estimated < budget:
        return None
    return (
        estimated,
        budget,
        f"Estimated Ollama input ({estimated} tokens) exceeds context budget ({budget}); skipped before calling Ollama.",
    )


def record_context_reassignment(
    orchestrator: AgentOrchestrator,
    *,
    role: str,
    task_id: str | None,
    skipped_routes: Sequence[tuple[str, int, int, str]],
    to_route: str,
) -> None:
    """Record a preflight context reassignment in run state without calling save_state."""
    if not skipped_routes:
        return
    from_routes = [route for route, _, _, _ in skipped_routes]
    estimated = max(est for _, est, _, _ in skipped_routes)
    budget = min(bgt for _, _, bgt, _ in skipped_routes)
    reason = skipped_routes[0][3]
    entry: dict[str, Any] = {
        "role": role,
        "task_id": task_id,
        "from_routes": from_routes,
        "to_route": to_route,
        "estimated_tokens": estimated,
        "context_budget": budget,
        "reason": reason,
    }
    orchestrator.state.setdefault("context_reassignments", []).append(entry)
    log.log_info(
        f"Reassigned {role}"
        + (f" ({task_id})" if task_id else "")
        + f" from {', '.join(from_routes)} to {to_route} due to Ollama context budget."
    )
