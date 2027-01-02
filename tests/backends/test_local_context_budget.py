"""Offline tests for local Ollama context budgeting, compaction, and preflight reassignment (#59)."""

from __future__ import annotations

import json
import time
from typing import Any
from unittest.mock import Mock

import pytest

from orchestrator.backends import ollama_client, telemetry, vendor_quota
from orchestrator.cli.run_lifecycle import clear_run_state
from orchestrator.delivery import verification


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
