"""Offline tests for local Ollama context budgeting, compaction, and preflight reassignment (#59)."""

from __future__ import annotations

import hashlib
import json
import sys
import time
from typing import Any
from unittest.mock import Mock

import pytest

from orchestrator.backends import ollama_client, telemetry, vendor_quota
from orchestrator.cli.main import main
from orchestrator.cli.run_lifecycle import clear_run_state
from orchestrator.delivery import verification
from tests.helpers.ai_company import write_ai_company


def _fake_http_response(content: str) -> Mock:
    response = Mock()
    response.status_code = 200
    response.text = ""
    response.raise_for_status = Mock()
    response.json = Mock(return_value={"message": {"content": content}})
    return response


def _estimate_tokens(messages: list[dict[str, Any]]) -> int:
    return (sum(len(m["content"].encode("utf-8")) for m in messages) + 2) // 3 + 512


def _make_reference_block(doc_path: str, size_bytes: int) -> str:
    body = (
        ("設計說明參考文件段落。\n" * ((size_bytes // 30) + 1))
        .encode("utf-8")[:size_bytes]
        .decode("utf-8", errors="ignore")
    )
    return (
        "<!-- REFERENCE-ONLY:START (context, not a file to create or edit) -->\n"
        "Referenced file contents (inlined automatically):\n\n"
        f"## {doc_path}\n\n{body}\n"
        "<!-- REFERENCE-ONLY:END -->"
    )


def _make_file_diff(path: str, payload_bytes: int, marker: str = "") -> str:
    line = f"+# {marker} " + ("x" * 70) + "\n"
    count = max(1, payload_bytes // len(line.encode("utf-8")))
    return (
        f"diff --git a/{path} b/{path}\n"
        "index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,1 +1,{count} @@\n" + (line * count)
    )


def _make_file_baseline(count: int) -> dict[str, dict[str, Any]]:
    return {
        f"pkg/module_{i:03d}.py": {"sha256": "a" * 64, "mode": 0o100644}
        for i in range(count)
    }


def _configure_catalog(app: Any, models: dict[str, dict[str, object]]) -> None:
    names = frozenset(models)
    app._ollama_chat_models_cache = (time.monotonic(), names, models, names)


def _setup_dev_app(
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    role_level: str,
    task_id: str,
    target_files: list[str],
    routes: list[list[str]],
    num_ctx: int = 32768,
    request_text: str = "Only modify the declared target files.",
    approval_baseline_count: int = 0,
) -> None:
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = num_ctx
    app.config["ollama_num_predict"] = 8192
    app.config["role_model_routes"][f"developer_{role_level}"] = routes
    app.request_path.write_text(request_text, encoding="utf-8")
    app.requirements_path.write_text(request_text, encoding="utf-8")
    app.plan_path.write_text("Implement the requested changes.", encoding="utf-8")
    app.state.update(
        state="IMPLEMENTING",
        code_revisions=0,
        tasks=[
            {
                "id": task_id,
                "description": f"Update {', '.join(target_files)}.",
                "target_files": target_files,
                "output_contract": {
                    "format": "file_blocks",
                    "response_must_start_with": "[FILE_START:",
                    "allow_prose": False,
                },
                "rd_level": role_level,
                "qa_level": role_level,
                "status": "pending",
            }
        ],
    )
    worker = f"rd-{role_level}-1"
    monkeypatch.setattr(
        app,
        "allocate_workers",
        lambda _role, ts: (
            [(worker, role_level)],
            {t["id"]: worker for t in ts},
        ),
    )
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)
    ollama_models = [
        model for backend, model in routes if backend == "ollama" and model != "auto"
    ]
    monkeypatch.setattr(
        ollama_client,
        "ollama_auto_candidates",
        lambda *_a, _models=ollama_models, **_k: list(_models),
    )
    app.record_implementation_approval("approve")
    if approval_baseline_count:
        extra = _make_file_baseline(approval_baseline_count)
        orig_evidence = app.implementation_approval_evidence

        def bloated_evidence() -> dict[str, Any]:
            ev = orig_evidence()
            ev["record"] = {
                **ev["record"],
                "baseline": {
                    **ev["record"].get("baseline", {}),
                    "file_baseline": extra,
                },
            }
            return ev

        monkeypatch.setattr(app, "implementation_approval_evidence", bloated_evidence)
        monkeypatch.setattr(app, "prepare_implementation", bloated_evidence)


def test_large_71k_uiux_specialist_input_is_compacted_to_fit_ollama_and_prioritizes_ui_diffs(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = 32768
    app.config["ollama_num_predict"] = 8192
    app.config["role_model_routes"]["uiux"] = [["ollama", "auto"]]
    candidates = ["qwen3.5:9b", "deepseek-r1:7b", "gemma4:e2b"]
    _configure_catalog(app, {name: {"context_length": 32768} for name in candidates})
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *_a, **_k: list(candidates)
    )
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)

    ref_doc = _make_reference_block("docs/ui_spec.md", 36_000)
    requirements = f"實作八字排盤畫面與響應式介面。\n\n{ref_doc}\n"
    plan = "修改模板與樣式並補齊後端計算。"
    approval_evidence = {
        "record": {
            "approval_id": "app-1",
            "decision": "approve",
            "source": "owner",
            "baseline": {
                "workspace": str(app.workspace),
                "file_baseline": _make_file_baseline(220),
            },
            "target_files": [f"src/file_{i}.py" for i in range(25)],
        },
        "matches_current_request_and_plan": True,
    }
    backend_diff = _make_file_diff("src/backend_engine.py", 100_000, "BACKEND_DIFF")
    test_diff = _make_file_diff("tests/test_engine.py", 50_000, "TEST_DIFF")
    html_diff = _make_file_diff("templates/bazi.html", 8_000, "HTML_UI_DIFF")
    css_diff = _make_file_diff("static/style.css", 7_000, "CSS_UI_DIFF")
    git_diff = backend_diff + test_diff + html_diff + css_diff
    raw_context = (
        f"Owner Approval Evidence:\n{json.dumps(approval_evidence, ensure_ascii=False)}\n\n"
        "Shared Git baseline: abc123\n\n"
        f"Task Git Diff (since shared baseline):\n{git_diff}\n\n"
        "Git Status (includes untracked files):\nM src/backend_engine.py\nM tests/test_engine.py\nM templates/bazi.html\nM static/style.css\n\n"
        "Untracked File Diffs:\nNone\n\n"
        "Target branch changes since shared baseline (master; context only):\nNone"
    )
    assert _estimate_tokens([{"content": requirements + plan + raw_context}]) >= 71_000

    captured: list[dict[str, Any]] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        captured.append(json)
        return _fake_http_response("UI/UX review OK: mobile layout verified.")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)
    app.state["specialists"] = [{"role": "uiux", "reason": "UI review"}]

    notes = app.consult_specialists(requirements, plan, context=raw_context)

    assert "uiux" in notes.lower()
    assert "UI/UX review OK" in app.specialist_review_path.read_text(encoding="utf-8")
    assert len(captured) == 1
    payload = captured[0]
    sent_tokens = _estimate_tokens(payload["messages"])
    assert sent_tokens < 32768
    assert payload["options"]["num_predict"] >= 4096
    user_prompt = payload["messages"][-1]["content"]
    assert "templates/bazi.html" in user_prompt
    assert "static/style.css" in user_prompt
    assert "HTML_UI_DIFF" in user_prompt
    assert "CSS_UI_DIFF" in user_prompt
    assert "src/backend_engine.py" in user_prompt
    assert "tests/test_engine.py" in user_prompt
    assert "TRUNCATED" in user_prompt
    assert "REFERENCE-ONLY" in user_prompt
    assert "設計說明參考文件段落" not in user_prompt


def test_large_43k_developer_middle_reference_bloat_compacts_and_runs_locally(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = initialized_orchestrator
    target_content = "def bazi_calc():\n" + ("    x = 1\n" * 1500)
    (app.workspace / "bazi.py").write_text(target_content, encoding="utf-8")
    ref_block = _make_reference_block("docs/bazi_design.md", 115_000)
    request_text = f"Only modify bazi.py.\n\n{ref_block}\n"
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T4",
        target_files=["bazi.py"],
        routes=[["ollama", "granite4.2:8b"], ["ollama", "llama3.1:8b"]],
        request_text=request_text,
        approval_baseline_count=200,
    )
    assert _estimate_tokens([{"content": request_text + target_content}]) >= 43_000
    saved_approval = json.dumps(app.state["implementation_approval"], sort_keys=True)
    captured: list[dict[str, Any]] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        captured.append(json)
        return _fake_http_response(
            "[FILE_START: bazi.py]\ndef bazi_calc():\n    return 42\n[FILE_END: bazi.py]"
        )

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)

    app.step_implementing()

    task = app.state["tasks"][0]
    assert task["status"] == "completed"
    assert int(task.get("revisions", 0)) == 0
    assert "context_promotions" not in task
    assert len(captured) == 1
    assert _estimate_tokens(captured[0]["messages"]) < 32768
    user_prompt = captured[0]["messages"][-1]["content"]
    assert (
        f"[CURRENT_FILE: bazi.py]\n{target_content}\n[END_CURRENT_FILE: bazi.py]"
        in user_prompt
    )
    assert "設計說明參考文件段落" not in user_prompt
    assert "REFERENCE-ONLY" in user_prompt
    assert (
        json.dumps(app.state["implementation_approval"], sort_keys=True)
        == saved_approval
    )


def test_multi_file_ollama_developer_task_splits_when_combined_prompt_exceeds_budget(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = initialized_orchestrator
    files = ["a.py", "b.py", "c.py"]
    for name in files:
        (app.workspace / name).write_text(
            "".join(f"x_{i:04d} = 1\n" for i in range(1180)), encoding="utf-8"
        )
    assert sum((app.workspace / name).stat().st_size for name in files) <= 40_000
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T4",
        target_files=files,
        routes=[["ollama", "granite4.2:8b"]],
        num_ctx=16384,
    )
    captured: list[dict[str, Any]] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        captured.append(json)
        prompt = json["messages"][-1]["content"]
        for name in files:
            if f"[CURRENT_FILE: {name}]" in prompt:
                return _fake_http_response(
                    f"[FILE_EDIT_START: {name}]\n[OLD]\nx_0000 = 1\n[NEW]\nx_0000 = 2\n[FILE_EDIT_END: {name}]"
                )
        raise AssertionError("No target file in prompt")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)

    app.step_implementing()

    assert [task["id"] for task in app.state["tasks"]] == ["T4-1", "T4-2", "T4-3"]
    assert all(task["status"] == "completed" for task in app.state["tasks"])
    assert all(
        task["output_contract"]["format"] == "file_edits" for task in app.state["tasks"]
    )
    assert len(captured) == 3
    assert all(_estimate_tokens(item["messages"]) < 16384 for item in captured)


def test_unavoidably_large_43k_mixed_route_task_reassigns_before_ollama_and_renders_report(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = initialized_orchestrator
    big_content = "DATA = '" + ("a" * 132_000) + "'\n"
    (app.workspace / "big.py").write_text(big_content, encoding="utf-8")
    ref_block = _make_reference_block("docs/arch.md", 2_000)
    request_text = f"Only modify big.py.\n\n{ref_block}\n"
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T4",
        target_files=["big.py"],
        routes=[
            ["ollama", "granite4.2:8b"],
            ["ollama", "llama3.1:8b"],
            ["agy", "auto:gemini-neon-medium"],
        ],
        request_text=request_text,
    )
    monkeypatch.setattr(
        ollama_client,
        "call_ollama",
        Mock(side_effect=AssertionError("call_ollama must not be called")),
    )
    monkeypatch.setattr(
        ollama_client,
        "ollama_post",
        Mock(side_effect=AssertionError("ollama_post must not be called")),
    )
    agy_prompts: list[str] = []

    def fake_agy(prompt: str, *_a: Any, **_k: Any) -> str:
        agy_prompts.append(prompt)
        return "[FILE_START: big.py]\nDATA = 'ok'\n[FILE_END: big.py]"

    monkeypatch.setattr(app, "call_agy", fake_agy)

    app.step_implementing()

    assert app.state["tasks"][0]["status"] == "completed"
    assert app.state["task_developer_calls"]["T4"] == 1
    assert len(agy_prompts) == 1
    assert "設計說明參考文件段落" in agy_prompts[0]
    assert (
        f"[CURRENT_FILE: big.py]\n{big_content}\n[END_CURRENT_FILE: big.py]"
        in agy_prompts[0]
    )

    usage_path = telemetry._usage_path(app)
    if usage_path.exists():
        records = [
            json.loads(line)
            for line in usage_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert not any(r.get("backend") == "ollama" for r in records)

    reassignments = app.state["context_reassignments"]
    assert len(reassignments) == 1
    entry = reassignments[0]
    assert entry["role"] == "developer_middle"
    assert entry["task_id"] == "T4"
    assert entry["from_routes"] == ["ollama/granite4.2:8b", "ollama/llama3.1:8b"]
    assert entry["to_route"] == "agy/auto:gemini-neon-medium"
    assert entry["estimated_tokens"] >= 43_000
    assert entry["context_budget"] == 32768

    evidence = verification.render_recorded_evidence(app)
    assert "## Context Reassignments (recorded by the orchestrator)" in evidence
    assert "developer_middle" in evidence
    assert "T4" in evidence
    assert "ollama/granite4.2:8b" in evidence
    assert "agy/auto:gemini-neon-medium" in evidence

    manager_prompts: list[str] = []
    monkeypatch.setattr(
        app.manager,
        "call_manager",
        lambda p, *_a, **_k: (manager_prompts.append(p) or "## Outcome\nDone."),
    )
    summary, _ = app.manager._write_summary("req", "reqs", "stat", "qa", "rev")
    assert "## Context Reassignments (recorded by the orchestrator)" in summary
    assert (
        "## Context Reassignments (recorded by the orchestrator)" in manager_prompts[0]
    )


def test_unavoidably_large_local_only_developer_promotes_without_ollama_call_and_renders_report(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = initialized_orchestrator
    big_content = "DATA = '" + ("b" * 132_000) + "'\n"
    (app.workspace / "big.py").write_text(big_content, encoding="utf-8")
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T4",
        target_files=["big.py"],
        routes=[["ollama", "granite4.2:8b"], ["ollama", "llama3.1:8b"]],
    )
    app.config["role_model_routes"]["developer_senior"] = [
        ["agy", "auto:gemini-neon-medium"]
    ]
    monkeypatch.setattr(
        ollama_client,
        "call_ollama",
        Mock(side_effect=AssertionError("call_ollama must not be called")),
    )
    monkeypatch.setattr(
        ollama_client,
        "ollama_post",
        Mock(side_effect=AssertionError("ollama_post must not be called")),
    )
    middle_weight = app.config["worker_weights"]["rd"]["middle"]

    app.step_implementing()

    task = app.state["tasks"][0]
    assert app.state["state"] == "IMPLEMENTING"
    assert app.state.get("task_developer_calls", {}).get("T4", 0) == 0
    assert "revisions" not in task
    assert app.config["worker_weights"]["rd"]["middle"] == middle_weight
    assert task["context_promotions"][0]["from"] == "developer_middle"
    assert task["context_promotions"][0]["to"] == "developer_senior"

    monkeypatch.setattr(
        app,
        "call_agy",
        Mock(return_value="[FILE_START: big.py]\nDATA = 'ok'\n[FILE_END: big.py]"),
    )
    app.step_implementing()

    assert app.state["tasks"][0]["status"] == "completed"
    evidence = verification.render_recorded_evidence(app)
    assert "## Context Reassignments (recorded by the orchestrator)" in evidence
    assert "developer_middle" in evidence
    assert "developer_senior" in evidence


def test_preflight_skips_smaller_context_ollama_model_for_larger_local_model(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = 32768
    app.config["role_model_routes"]["developer_middle"] = [
        ["ollama", "small:4k"],
        ["ollama", "large:32k"],
    ]
    _configure_catalog(
        app,
        {
            "small:4k": {"context_length": 4096},
            "large:32k": {"context_length": 32768},
        },
    )
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)
    monkeypatch.setattr(
        ollama_client,
        "ollama_auto_candidates",
        lambda *_a, **_k: ["small:4k", "large:32k"],
    )
    calls: list[str] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        calls.append(json["model"])
        return _fake_http_response("ok")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)
    prompt = "x" * 16_500  # ~6012 tokens: exceeds 4096, fits 32768

    result = app.call_role_model_routes("developer_middle", prompt)

    assert result == "ok"
    assert calls == ["large:32k"]
    reassignments = app.state["context_reassignments"]
    assert len(reassignments) == 1
    assert reassignments[0]["from_routes"] == ["ollama/small:4k"]
    assert reassignments[0]["to_route"] == "ollama/large:32k"
    assert reassignments[0]["context_budget"] == 4096


def test_small_inputs_cloud_first_roles_and_reset_behavior_are_unchanged(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = 32768
    app.config["role_model_routes"]["uiux"] = [["ollama", "gemma4:e2b"]]
    app.config["role_model_routes"]["ra"] = [["agy", "auto:gemini-neon-medium"]]
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *_a, **_k: ["gemma4:e2b"]
    )

    ref_block = _make_reference_block("docs/small.md", 300)
    small_reqs = f"Small requirement.\n\n{ref_block}\n"
    uiux_prompts: list[str] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        uiux_prompts.append(json["messages"][-1]["content"])
        return _fake_http_response("small ok")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)
    app.state["specialists"] = [{"role": "uiux", "reason": "small UI"}]
    app.consult_specialists(small_reqs, "small plan", context="small ctx")
    assert len(uiux_prompts) == 1
    assert "TRUNCATED" not in uiux_prompts[0]
    assert "docs/small.md" in uiux_prompts[0]
    assert "設計說明參考文件段落" in uiux_prompts[0]

    # Cloud-first specialist with large input is not compacted.
    large_ref = _make_reference_block("docs/huge.md", 150_000)
    large_reqs = f"Large RA requirement.\n\n{large_ref}\n"
    ra_prompts: list[str] = []

    def fake_agy(prompt: str, *_a: Any, **_k: Any) -> str:
        ra_prompts.append(prompt)
        return "ra ok"

    monkeypatch.setattr(app, "call_agy", fake_agy)
    app.state["specialists"] = [{"role": "ra", "reason": "huge RA"}]
    app.consult_specialists(large_reqs, "plan", context="ctx")
    assert len(ra_prompts) == 1
    assert "TRUNCATED" not in ra_prompts[0]
    assert "設計說明參考文件段落" in ra_prompts[0]

    # Small multi-file local task is not split.
    for name in ("s1.py", "s2.py"):
        (app.workspace / name).write_text("v = 1\n", encoding="utf-8")
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T1",
        target_files=["s1.py", "s2.py"],
        routes=[["ollama", "gemma4:e2b"]],
    )
    dev_prompts: list[str] = []

    def fake_dev_post(
        _orch: Any, _url: str, *, json: dict[str, Any], **_k: Any
    ) -> Mock:
        dev_prompts.append(json["messages"][-1]["content"])
        return _fake_http_response(
            "[FILE_EDIT_START: s1.py]\n[OLD]\nv = 1\n[NEW]\nv = 2\n[FILE_EDIT_END: s1.py]\n"
            "[FILE_EDIT_START: s2.py]\n[OLD]\nv = 1\n[NEW]\nv = 2\n[FILE_EDIT_END: s2.py]"
        )

    monkeypatch.setattr(ollama_client, "ollama_post", fake_dev_post)
    app.step_implementing()
    assert [t["id"] for t in app.state["tasks"]] == ["T1"]
    assert "TRUNCATED" not in dev_prompts[0]

    # Cloud-first developer_senior is not compacted even with large reference bloat.
    big_req = f"Only modify s1.py.\n\n{large_ref}\n"
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="senior",
        task_id="T2",
        target_files=["s1.py"],
        routes=[["codex", "auto"]],
        request_text=big_req,
    )
    codex_prompts: list[str] = []

    def fake_codex(prompt: str, *_a: Any, **_k: Any) -> str:
        codex_prompts.append(prompt)
        return "[FILE_START: s1.py]\nv = 3\n[FILE_END: s1.py]"

    monkeypatch.setattr(app, "call_codex", fake_codex)
    app.step_implementing()
    assert len(codex_prompts) == 1
    assert "TRUNCATED" not in codex_prompts[0]
    assert "設計說明參考文件段落" in codex_prompts[0]

    # No reassignment record -> heading omitted.
    app.state.pop("context_reassignments", None)
    assert "## Context Reassignments" not in verification.render_recorded_evidence(app)

    # clear_run_state removes context_reassignments on both reset and reject.
    for reason in ("reset", "reject"):
        app.state["context_reassignments"] = [{"role": "developer_middle"}]
        clear_run_state(app, "PLANNING", discard_worktree=True, reason=reason)
        assert "context_reassignments" not in app.state


def _make_raw_diff(
    header_a: str, header_b: str, payload_bytes: int, marker: str
) -> str:
    line = f"+# {marker} " + ("y" * 70) + "\n"
    count = max(1, payload_bytes // len(line.encode("utf-8")))
    return (
        f"diff --git {header_a} {header_b}\n"
        "index 1111111..2222222 100644\n"
        f"--- {header_a}\n"
        f"+++ {header_b}\n"
        f"@@ -1,1 +1,{count} @@\n" + (line * count)
    )


def _dir_digests(root: Any) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_uiux_specialist_prioritizes_git_quoted_and_space_ui_diffs(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real git diff headers for non-ASCII quoted paths and paths with spaces must be parsed and prioritized."""
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = 16384
    app.config["ollama_num_predict"] = 4096
    app.config["role_model_routes"]["uiux"] = [["ollama", "gemma4:e2b"]]
    _configure_catalog(app, {"gemma4:e2b": {"context_length": 16384}})
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *_a, **_k: ["gemma4:e2b"]
    )
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)

    # Heavy backend diffs precede the UI diffs so priority ordering is decisive.
    backend_diffs = "".join(
        _make_file_diff(f"src/engine_{i}.py", 25_000, f"BACKEND_{i}") for i in range(12)
    )
    # Exact git diff header format for non-ASCII UTF-8 filename `templates/八字.html`
    quoted_ui_diff = _make_raw_diff(
        '"a/templates/\\345\\205\\253\\345\\255\\227.html"',
        '"b/templates/\\345\\205\\253\\345\\255\\227.html"',
        3_000,
        "QUOTED_ZH_HTML_DIFF",
    )
    # Exact git diff header format for a filename containing spaces
    space_ui_diff = _make_raw_diff(
        "a/templates/bazi view.html",
        "b/templates/bazi view.html",
        3_000,
        "SPACE_HTML_UI_DIFF",
    )
    git_diff = backend_diffs + quoted_ui_diff + space_ui_diff
    raw_context = (
        "Shared Git baseline: abc123\n\n"
        f"Task Git Diff (since shared baseline):\n{git_diff}\n\n"
        "Git Status (includes untracked files):\nM src/engine_0.py\n\n"
        "Untracked File Diffs:\nNone\n\n"
        "Target branch changes since shared baseline (master; context only):\nNone"
    )
    captured: list[dict[str, Any]] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        captured.append(json)
        return _fake_http_response("UI/UX quoted path review ok.")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)
    app.state["specialists"] = [{"role": "uiux", "reason": "UI review"}]

    app.consult_specialists(
        "Review UI templates.", "Update HTML views.", context=raw_context
    )

    assert len(captured) == 1
    assert _estimate_tokens(captured[0]["messages"]) < 16384
    user_prompt = captured[0]["messages"][-1]["content"]
    assert "QUOTED_ZH_HTML_DIFF" in user_prompt
    assert "SPACE_HTML_UI_DIFF" in user_prompt
    assert "templates/bazi view.html" in user_prompt
    assert "- diff (" not in user_prompt


def test_generic_security_specialist_compacts_large_untracked_diffs_and_prioritizes_auth(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Specialists without a dedicated agent class (e.g. security) compact large untracked diffs."""
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = 16384
    app.config["ollama_num_predict"] = 4096
    app.config["role_model_routes"]["security"] = [["ollama", "gemma4:e2b"]]
    _configure_catalog(app, {"gemma4:e2b": {"context_length": 16384}})
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *_a, **_k: ["gemma4:e2b"]
    )
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)

    unrelated = "".join(
        _make_file_diff(f"src/report_{i}.py", 45_000, f"REPORT_{i}") for i in range(3)
    )
    tests_diff = _make_file_diff("tests/test_auth_policy.py", 35_000, "TEST_AUTH_DIFF")
    auth_diff = _make_file_diff("src/auth_guard.py", 3_500, "AUTH_SECURITY_DIFF")
    untracked_diffs = unrelated + tests_diff + auth_diff
    raw_context = (
        "Shared Git baseline: abc123\n\n"
        "Task Git Diff (since shared baseline):\n\n\n"
        "Git Status (includes untracked files):\n?? src/auth_guard.py\n\n"
        f"Untracked File Diffs:\n{untracked_diffs}\n\n"
        "Target branch changes since shared baseline (master; context only):\nNone"
    )
    captured: list[dict[str, Any]] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        captured.append(json)
        return _fake_http_response("Security review OK.")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)
    app.state["specialists"] = [{"role": "security", "reason": "Auth audit"}]

    notes = app.consult_specialists(
        "Harden auth.", "Add guard module.", context=raw_context
    )

    assert "Security review OK." in notes
    assert len(captured) == 1
    assert _estimate_tokens(captured[0]["messages"]) < 16384
    user_prompt = captured[0]["messages"][-1]["content"]
    assert "src/auth_guard.py" in user_prompt
    assert "AUTH_SECURITY_DIFF" in user_prompt
    assert "src/report_0.py" in user_prompt
    assert "tests/test_auth_policy.py" in user_prompt
    assert "TRUNCATED" in user_prompt


def test_developer_compacts_read_only_reference_and_feedback_preserving_target_file(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """READ_ONLY_REFERENCE and oversized feedback compact while CURRENT_FILE stays verbatim."""
    app = initialized_orchestrator
    target_content = "# 繁體中文說明\n" + ("段落內容說明。\n" * 400)
    readme_en = "# English Reference\n" + ("Reference documentation line.\n" * 1600)
    (app.workspace / "README_zh-TW.md").write_text(target_content, encoding="utf-8")
    (app.workspace / "README.md").write_text(readme_en, encoding="utf-8")

    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T9",
        target_files=["README_zh-TW.md"],
        routes=[["ollama", "gemma4:e2b"]],
        num_ctx=16384,
        request_text="Sync README_zh-TW.md with README.md.\n" + ("Details. " * 1200),
    )
    app.state["code_revisions"] = 1
    app.reviewer_output_path.write_text(
        "REJECTED\n\n" + ("- Fix heading alignment details.\n" * 450),
        encoding="utf-8",
    )
    captured: list[dict[str, Any]] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        captured.append(json)
        return _fake_http_response(
            "[FILE_START: README_zh-TW.md]\n# 繁體中文說明\n已更新。\n[FILE_END: README_zh-TW.md]"
        )

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)

    app.step_implementing()

    task = app.state["tasks"][0]
    assert task["status"] == "completed"
    assert "context_promotions" not in task
    assert len(captured) == 1
    assert _estimate_tokens(captured[0]["messages"]) < 16384
    user_prompt = captured[0]["messages"][-1]["content"]
    assert (
        f"[CURRENT_FILE: README_zh-TW.md]\n{target_content}\n[END_CURRENT_FILE: README_zh-TW.md]"
        in user_prompt
    )
    assert "[READ_ONLY_REFERENCE: README.md]" in user_prompt
    assert "TRUNCATED" in user_prompt


def test_task_backend_override_controls_developer_compaction(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """task_backend_overrides flips whether a Developer task is treated as local-first."""
    app = initialized_orchestrator
    (app.workspace / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    large_ref = _make_reference_block("docs/spec.md", 115_000)
    request_text = f"Update mod.py.\n\n{large_ref}\n"

    # Cloud-first developer_senior overridden to ollama -> must compact and run locally.
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="senior",
        task_id="T1",
        target_files=["mod.py"],
        routes=[["codex", "auto"], ["ollama", "gemma4:e2b"]],
        request_text=request_text,
    )
    app.state["task_backend_overrides"] = {"T1": "ollama"}
    ollama_prompts: list[str] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        ollama_prompts.append(json["messages"][-1]["content"])
        return _fake_http_response(
            "[FILE_START: mod.py]\nVALUE = 2\n[FILE_END: mod.py]"
        )

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)
    monkeypatch.setattr(
        app, "call_codex", Mock(side_effect=AssertionError("codex should not run"))
    )

    app.step_implementing()

    assert app.state["tasks"][0]["status"] == "completed"
    assert len(ollama_prompts) == 1
    assert "REFERENCE-ONLY" in ollama_prompts[0]
    assert "設計說明參考文件段落" not in ollama_prompts[0]

    # Local-first developer_middle overridden to codex -> must NOT compact.
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T2",
        target_files=["mod.py"],
        routes=[["ollama", "gemma4:e2b"], ["codex", "auto"]],
        request_text=request_text,
    )
    app.state["task_backend_overrides"] = {"T2": "codex"}
    codex_prompts: list[str] = []

    def fake_codex(prompt: str, *_a: Any, **_k: Any) -> str:
        codex_prompts.append(prompt)
        return "[FILE_START: mod.py]\nVALUE = 3\n[FILE_END: mod.py]"

    monkeypatch.setattr(app, "call_codex", fake_codex)
    monkeypatch.setattr(
        ollama_client,
        "ollama_post",
        Mock(side_effect=AssertionError("ollama should not run")),
    )

    app.step_implementing()

    assert app.state["tasks"][0]["status"] == "completed"
    assert len(codex_prompts) == 1
    assert "設計說明參考文件段落" in codex_prompts[0]


@pytest.mark.parametrize("bad_ctx", [0, -1024])
def test_non_positive_ollama_num_ctx_preserves_value_error_instead_of_preflight_skip(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch, bad_ctx: int
) -> None:
    """Invalid non-positive ollama_num_ctx must surface ValueError rather than preflight skip."""
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = bad_ctx
    app.config["role_model_routes"]["developer_middle"] = [["ollama", "gemma4:e2b"]]
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *_a, **_k: ["gemma4:e2b"]
    )
    post = Mock(side_effect=AssertionError("ollama_post must not be reached"))
    monkeypatch.setattr(ollama_client, "ollama_post", post)

    with pytest.raises(RuntimeError) as exc_info:
        app.call_role_model_routes("developer_middle", "Small prompt.")

    assert not isinstance(exc_info.value, ollama_client.InputContextExceeded)
    assert "positive" in str(exc_info.value)
    assert post.call_count == 0


def test_preflight_skip_does_not_mark_ollama_route_as_failed_for_later_smaller_calls(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skipping an Ollama route for an oversized prompt must not poison it for subsequent calls."""
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = 4096
    app.config["role_model_routes"]["developer_middle"] = [
        ["ollama", "gemma4:e2b"],
        ["agy", "auto:gemini-neon-medium"],
    ]
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *_a, **_k: ["gemma4:e2b"]
    )
    ollama_calls: list[str] = []

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        ollama_calls.append(json["model"])
        return _fake_http_response("local answer")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)
    monkeypatch.setattr(app, "call_agy", Mock(return_value="cloud answer"))

    large_result = app.call_role_model_routes("developer_middle", "x" * 20_000)
    assert large_result == "cloud answer"
    assert ollama_calls == []
    assert "ollama/gemma4:e2b" not in app.state.get("failed_model_routes", [])

    small_result = app.call_role_model_routes("developer_middle", "short prompt")
    assert small_result == "local answer"
    assert ollama_calls == ["gemma4:e2b"]


def test_task_cli_preflight_overflow_exits_3_and_reassignment_writes_no_files(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    no_git: Any,
) -> None:
    """Stateless `task` CLI preserves exit code 3 on preflight skip and writes nothing on reassignment."""
    ollama_mock = Mock(side_effect=AssertionError("call_ollama must not run"))
    monkeypatch.setattr("orchestrator.backends.ollama_client.call_ollama", ollama_mock)
    monkeypatch.setattr(
        "orchestrator.backends.ollama_client.ollama_auto_candidates",
        Mock(return_value=["gemma4:e2b"]),
    )
    monkeypatch.setattr(
        "orchestrator.backends.vendor_quota.backend_available", Mock(return_value=True)
    )

    # Case A: local-only route overflows -> preflight skips without calling Ollama, exits 3.
    dir_a = tmp_path / "case_a"
    dir_a.mkdir()
    monkeypatch.chdir(dir_a)
    ws_a = dir_a / "ws"
    ws_a.mkdir()
    (ws_a / "keep.txt").write_text("unchanged", encoding="utf-8")
    prompt_a = dir_a / "big_prompt.txt"
    prompt_a.write_text("x" * 25_000, encoding="utf-8")
    write_ai_company(
        dir_a,
        config_overrides={
            "ollama_router_enabled": False,
            "ollama_num_ctx": 4096,
            "role_model_routes": {"assistant": [["ollama", "auto"]]},
        },
    )
    before_a = _dir_digests(dir_a)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "task",
            "--role",
            "assistant",
            "--prompt-file",
            str(prompt_a),
            "--workspace",
            str(ws_a),
            "--json",
        ],
    )
    code_a = main()
    out_a = json.loads(capsys.readouterr().out)
    assert code_a == 3
    assert out_a["status"] == "failed"
    assert ollama_mock.call_count == 0
    assert _dir_digests(dir_a) == before_a

    # Case B: mixed route skips Ollama and succeeds via codex without writing state.json.
    dir_b = tmp_path / "case_b"
    dir_b.mkdir()
    monkeypatch.chdir(dir_b)
    ws_b = dir_b / "ws"
    ws_b.mkdir()
    (ws_b / "keep.txt").write_text("unchanged", encoding="utf-8")
    prompt_b = dir_b / "big_prompt.txt"
    prompt_b.write_text("x" * 25_000, encoding="utf-8")
    write_ai_company(
        dir_b,
        config_overrides={
            "ollama_router_enabled": False,
            "ollama_num_ctx": 4096,
            "role_model_routes": {"assistant": [["ollama", "auto"], ["codex", "auto"]]},
        },
    )
    monkeypatch.setattr(
        "orchestrator.backends.backends.call_codex", Mock(return_value="cloud reply")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orchestrator.py",
            "task",
            "--role",
            "assistant",
            "--prompt-file",
            str(prompt_b),
            "--workspace",
            str(ws_b),
            "--json",
        ],
    )
    before_b = _dir_digests(dir_b)
    code_b = main()
    out_b = json.loads(capsys.readouterr().out)
    assert (code_b or 0) == 0
    assert out_b["status"] == "ok"
    assert out_b["backend"] == "codex"
    assert out_b["result"] == "cloud reply"
    assert ollama_mock.call_count == 0
    assert _dir_digests(dir_b) == before_b


def test_render_context_reassignments_handles_malformed_state_and_combines_specialist_and_promotion(
    initialized_orchestrator: Any,
) -> None:
    """Malformed state is ignored defensively; valid specialist reassignments and promotions render together."""
    app = initialized_orchestrator
    app.state["context_reassignments"] = "not-a-list"
    app.state["tasks"] = "not-a-list"
    assert verification.render_context_reassignments(app) == ""
    assert "## Context Reassignments" not in verification.render_recorded_evidence(app)

    app.state["context_reassignments"] = [
        123,
        {"role": "uiux", "from_routes": [], "to_route": "agy/x"},
        {"role": "uiux", "from_routes": ["ollama/m1"]},
    ]
    app.state["tasks"] = [
        "bad-task",
        {"id": "T1", "context_promotions": "bad"},
        {"id": "T2", "context_promotions": [None, {"from": "developer_junior"}]},
    ]
    assert verification.render_context_reassignments(app) == ""

    long_reason = "R" * 260
    app.state["context_reassignments"] = [
        {
            "role": "uiux",
            "task_id": None,
            "from_routes": ["ollama/small:4k"],
            "to_route": "agy/auto:gemini-neon-medium",
            "estimated_tokens": 9000,
            "context_budget": 4096,
        }
    ]
    app.state["tasks"] = [
        {
            "id": "T7",
            "context_promotions": [
                {
                    "from": "developer_junior",
                    "to": "developer_middle",
                    "reason": long_reason,
                }
            ],
        }
    ]
    rendered = verification.render_recorded_evidence(app)
    assert "## Context Reassignments (recorded by the orchestrator)" in rendered
    assert (
        "- uiux: skipped ollama/small:4k, reassigned to agy/auto:gemini-neon-medium "
        "(est. 9000 tokens vs. budget 4096)"
    ) in rendered
    assert "(None)" not in rendered
    assert (
        f"- developer_junior (T7): promoted to developer_middle ({'R' * 200})"
        in rendered
    )
    assert "R" * 201 not in rendered


def test_multi_file_split_triggers_on_revision_feedback_and_skips_promoted_cloud_role(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Revision feedback overhead can trigger local split, while a promoted cloud role does not split."""
    app = initialized_orchestrator
    files = ["m1.py", "m2.py"]
    for name in files:
        (app.workspace / name).write_text(
            "".join(f"v_{i:04d} = 1\n" for i in range(620)), encoding="utf-8"
        )
    # ~13.6 KB total (<= 40_000 bytes): fits 8192-ctx target on revision 0, overflows with revision feedback.
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T5",
        target_files=files,
        routes=[["ollama", "gemma4:e2b"]],
        num_ctx=8192,
    )
    app.config["role_model_routes"]["developer_senior"] = [["codex", "auto"]]

    # Promoted to cloud-first developer_senior -> stays unsplit even on revision 1.
    app.state["code_revisions"] = 1
    app.state["task_developer_promotions"] = {
        "T5": {"developer_middle": "developer_senior"}
    }
    codex_mock = Mock(
        return_value=(
            "[FILE_EDIT_START: m1.py]\n[OLD]\nv_0000 = 1\n[NEW]\nv_0000 = 2\n[FILE_EDIT_END: m1.py]\n"
            "[FILE_EDIT_START: m2.py]\n[OLD]\nv_0000 = 1\n[NEW]\nv_0000 = 2\n[FILE_EDIT_END: m2.py]"
        )
    )
    monkeypatch.setattr(app, "call_codex", codex_mock)
    app.step_implementing()
    assert [t["id"] for t in app.state["tasks"]] == ["T5"]

    # Unpromoted local-first developer_middle on revision 1 -> splits into T5-1, T5-2.
    _setup_dev_app(
        app,
        monkeypatch,
        role_level="middle",
        task_id="T5",
        target_files=files,
        routes=[["ollama", "gemma4:e2b"]],
        num_ctx=8192,
    )
    app.state["code_revisions"] = 1
    app.state.pop("task_developer_promotions", None)

    def fake_post(_orch: Any, _url: str, *, json: dict[str, Any], **_k: Any) -> Mock:
        prompt = json["messages"][-1]["content"]
        for name in files:
            if f"[CURRENT_FILE: {name}]" in prompt:
                return _fake_http_response(
                    f"[FILE_EDIT_START: {name}]\n[OLD]\nv_0000 = 2\n[NEW]\nv_0000 = 3\n[FILE_EDIT_END: {name}]"
                )
        raise AssertionError("No target file in prompt")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_post)
    app.step_implementing()
    assert [t["id"] for t in app.state["tasks"]] == ["T5-1", "T5-2"]
    assert all(t["status"] == "completed" for t in app.state["tasks"])


def test_specialist_multibyte_utf8_compaction_and_model_limit_cloud_reassignment(
    initialized_orchestrator: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multibyte UTF-8 stays valid after compaction, and per-model context_length triggers cloud reassignment."""
    app = initialized_orchestrator
    app.config["ollama_router_enabled"] = False
    app.config["ollama_num_ctx"] = 32768
    app.config["ollama_num_predict"] = 4096
    app.config["role_model_routes"]["uiux"] = [
        ["ollama", "small:4k"],
        ["agy", "auto:gemini-neon-medium"],
    ]
    _configure_catalog(app, {"small:4k": {"context_length": 4096}})
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *_a, **_k: ["small:4k"]
    )
    monkeypatch.setattr(vendor_quota, "backend_available", lambda *_a, **_k: True)
    monkeypatch.setattr(
        ollama_client,
        "ollama_post",
        Mock(
            side_effect=AssertionError("small:4k must be skipped before calling Ollama")
        ),
    )
    agy_prompts: list[str] = []

    def fake_agy(prompt: str, *_a: Any, **_k: Any) -> str:
        agy_prompts.append(prompt)
        return "Cloud UI/UX review ok."

    monkeypatch.setattr(app, "call_agy", fake_agy)
    app.state["specialists"] = [{"role": "uiux", "reason": "UI audit"}]

    # ~10K tokens: fits 32K host budget, exceeds small:4k's 4096 context_length -> reassigned to agy.
    mid_reqs = "🚀八字排盤介面規格。\n" * 1000
    notes = app.consult_specialists(mid_reqs, "plan", context="ctx")
    assert "Cloud UI/UX review ok." in notes
    assert len(agy_prompts) == 1
    assert app.state["context_reassignments"][-1]["role"] == "uiux"
    assert app.state["context_reassignments"][-1]["task_id"] is None
    assert app.state["context_reassignments"][-1]["from_routes"] == ["ollama/small:4k"]
    assert (
        app.state["context_reassignments"][-1]["to_route"]
        == "agy/auto:gemini-neon-medium"
    )
    assert app.state["context_reassignments"][-1]["context_budget"] == 4096

    # Now test valid UTF-8 compaction on huge multibyte text when fitting a local 16K model.
    app.config["ollama_num_ctx"] = 16384
    app.config["role_model_routes"]["uiux"] = [["ollama", "big:16k"]]
    _configure_catalog(app, {"big:16k": {"context_length": 16384}})
    monkeypatch.setattr(
        ollama_client, "ollama_auto_candidates", lambda *_a, **_k: ["big:16k"]
    )
    local_prompts: list[str] = []

    def fake_local_post(
        _orch: Any, _url: str, *, json: dict[str, Any], **_k: Any
    ) -> Mock:
        local_prompts.append(json["messages"][-1]["content"])
        return _fake_http_response("Local UTF-8 review ok.")

    monkeypatch.setattr(ollama_client, "ollama_post", fake_local_post)
    huge_utf8 = "HEAD_標記🚀\n" + ("八字命盤視覺設計🎉\n" * 4500) + "TAIL_標記🏁\n"
    app.consult_specialists(huge_utf8, "方案", context="背景")
    assert len(local_prompts) == 1
    # Must encode cleanly as UTF-8 and preserve head + tail markers.
    local_prompts[0].encode("utf-8")
    assert "HEAD_標記🚀" in local_prompts[0]
    assert "TAIL_標記🏁" in local_prompts[0]
    assert "TRUNCATED" in local_prompts[0]
