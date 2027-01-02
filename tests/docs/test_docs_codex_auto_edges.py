"""Additional edge-case and documentation-accuracy checks for Codex auto selection (#91)."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, cloud_routing, model_router
from orchestrator.backends.cloud_routing import ModelDiscoveryError
from orchestrator.core.config import DEFAULT_CONFIG
from tests.helpers.paths import REPO_ROOT
from verify_alignment import READMES

STALE_RUNTIME_SELECTION_CLAIMS = {
    "README.md": "discovery or scoring failures keep the existing route order and auto behavior",
    "README_zh-TW.md": "探索或評分失敗時，保留既有路由順序與 auto 行為",
    "README_zh-CN.md": "发现或评分失败时，保留原路由顺序及 auto 行为",
    "README_ja.md": "検出や評価に失敗した場合は従来の route 順序と auto 動作を維持します",
    "README_ru.md": "при сбое обнаружения или оценки сохраняются прежний порядок маршрутов и поведение auto",
}

AUTO_SECTION_HEADINGS = {
    "README.md": "## Automatic model selection",
    "README_zh-TW.md": "## 自動選型說明",
    "README_zh-CN.md": "## 自动选择模型",
    "README_ja.md": "## 自動モデル選択",
    "README_ru.md": "## Automatic model selection",
}


def _auto_section(text: str, heading: str) -> str:
    start = text.index(heading)
    rest = text[start + len(heading) :]
    subsection = rest.find("\n### ")
    return rest if subsection == -1 else rest[:subsection]


def _make_catalog(
    supported_levels: list[str],
    default_level: str | None = None,
    slug: str = "gpt-6.1-sol",
) -> dict[str, dict]:
    return {
        slug: {
            "slug": slug,
            "display_name": "GPT 6.1 Sol",
            "description": "General coding model",
            "visibility": "list",
            "supported_in_api": True,
            "default_reasoning_level": default_level,
            "supported_reasoning_levels": [
                {"effort": level, "description": f"{level} effort"}
                for level in supported_levels
            ],
        }
    }


def test_all_five_readmes_distinguish_discovery_and_scoring_failures_and_effort_details():
    assert set(READMES) == set(STALE_RUNTIME_SELECTION_CLAIMS)
    assert set(READMES) == set(AUTO_SECTION_HEADINGS)

    for name in READMES:
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert (
            STALE_RUNTIME_SELECTION_CLAIMS[name] not in text
        ), f"Blurry discovery/scoring claim still present in {name}"

        auto_section = _auto_section(text, AUTO_SECTION_HEADINGS[name])
        for token in ("default_reasoning_level", "model_reasoning_effort"):
            assert token in auto_section, f"{name} auto section must mention `{token}`"


def test_manual_reasoning_effort_row_pairs_each_role_with_its_actual_default():
    manual = (REPO_ROOT / "docs" / "zh-TW" / "軟體手冊.md").read_text(encoding="utf-8")
    rows = [
        line
        for line in manual.splitlines()
        if re.match(r"^\|\s*`reasoning_effort`\s*\|", line)
    ]
    assert len(rows) == 1
    columns = [col.strip() for col in rows[0].strip().strip("|").split("|")]
    assert len(columns) == 3
    default_cell = columns[1]

    # Split each clause like "`manager`、`architect`、`reviewer` 為 `medium`"
    parsed_defaults: dict[str, str] = {}
    for clause in re.split(r"[，,]", default_cell):
        roles_part, sep, value_part = clause.partition("為")
        assert sep, f"Unexpected default cell format: {default_cell!r}"
        values = re.findall(r"`([^`]+)`", value_part)
        assert len(values) == 1, f"Expected one default value in {clause!r}"
        for role in re.findall(r"`([^`]+)`", roles_part):
            parsed_defaults[role] = values[0]

    assert parsed_defaults == DEFAULT_CONFIG["reasoning_effort"]


def test_manual_guide_fsm_and_changelog_include_exact_codex_auto_contracts():
    manual = (REPO_ROOT / "docs" / "zh-TW" / "軟體手冊.md").read_text(encoding="utf-8")
    start = manual.index("## 設定")
    end = manual.index("## 本機模型升級", start)
    settings = manual[start:end]
    for token in (
        "ModelDiscoveryError",
        "model_reasoning_effort",
        'visibility == "list"',
        "supported_in_api",
        "Gemini Decisions API",
        "xhigh",
    ):
        assert token in settings, f"Missing `{token}` in manual settings section"

    fsm_doc = (REPO_ROOT / "docs" / "workflow-fsm.md").read_text(encoding="utf-8")
    effort_bullets = [
        line for line in fsm_doc.splitlines() if "reasoning_effort" in line
    ]
    assert len(effort_bullets) == 1
    for token in ("auto", "default_reasoning_level", "model_reasoning_effort"):
        assert (
            token in effort_bullets[0]
        ), f"Missing `{token}` in workflow-fsm Codex bullet"

    guide = (REPO_ROOT / "docs" / "zh-TW" / "操作說明.md").read_text(encoding="utf-8")
    assert "default_reasoning_level" in guide

    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased_start = changelog.index("## [Unreleased]")
    next_release = re.search(
        r"^## \[(?!Unreleased\])", changelog[unreleased_start:], re.M
    )
    unreleased = (
        changelog[unreleased_start:]
        if next_release is None
        else changelog[unreleased_start : unreleased_start + next_release.start()]
    )
    docs_start = unreleased.index("### Docs")
    next_sub = re.search(r"^### ", unreleased[docs_start + 1 :], re.M)
    docs_section = (
        unreleased[docs_start:]
        if next_sub is None
        else unreleased[docs_start : docs_start + 1 + next_sub.start()]
    )
    for token in ("#91", "codex debug models", "reasoning_effort"):
        assert token in docs_section, f"Missing `{token}` in CHANGELOG Unreleased Docs"


def test_select_codex_model_filters_unsupported_efforts_before_router_and_single_check(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["reasoning_effort"]["reviewer"] = "high"
    monkeypatch.setattr(app, "_get_compact_task_summary", lambda role, prompt: "review")

    # One allowed effort plus disallowed `xhigh`: must skip effort router call.
    monkeypatch.setattr(
        cloud_routing,
        "discover_codex_models",
        lambda: _make_catalog(["xhigh", "low"], default_level="xhigh"),
    )
    router_calls: list[list[str]] = []

    def fake_router(orchestrator, role, candidates, summary, **kwargs):
        router_calls.append(list(candidates))
        return ["gpt-6.1-sol"] if len(router_calls) == 1 else None

    monkeypatch.setattr(model_router, "route_ollama_model_with_router", fake_router)
    model, effort = cloud_routing.select_codex_model(app, "reviewer", "review code")
    assert (model, effort) == ("gpt-6.1-sol", "low")
    assert router_calls == [["gpt-6.1-sol"]]

    # Two allowed efforts plus `xhigh`: router receives only allowed efforts, and
    # unsupported default `xhigh` is ignored in favor of the first allowed effort.
    app.config["reasoning_effort"].pop("reviewer", None)
    router_calls.clear()
    monkeypatch.setattr(
        cloud_routing,
        "discover_codex_models",
        lambda: _make_catalog(["xhigh", "medium", "high"], default_level="xhigh"),
    )
    model, effort = cloud_routing.select_codex_model(app, "reviewer", "review code")
    assert (model, effort) == ("gpt-6.1-sol", "medium")
    assert router_calls == [["gpt-6.1-sol"], ["medium", "high"]]


def test_select_codex_model_falls_back_when_router_returns_only_invalid_choices(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["reasoning_effort"]["reviewer"] = "high"
    monkeypatch.setattr(app, "_get_compact_task_summary", lambda role, prompt: "review")
    catalog = {
        **_make_catalog(
            ["low", "medium", "high"], default_level="low", slug="gpt-6.1-sol"
        ),
        **_make_catalog(["low", "high"], default_level="low", slug="gpt-6-luna"),
    }
    monkeypatch.setattr(cloud_routing, "discover_codex_models", lambda: catalog)

    call_count = 0

    def bad_router(orchestrator, role, candidates, summary, **kwargs):
        nonlocal call_count
        call_count += 1
        return ["gpt-6-astra", "unknown"] if call_count == 1 else ["xhigh", "invalid"]

    monkeypatch.setattr(model_router, "route_ollama_model_with_router", bad_router)

    model, effort = cloud_routing.select_codex_model(app, "reviewer", "review code")
    assert model == "gpt-6.1-sol"
    assert effort == "high"
    assert call_count == 2


def test_call_codex_auto_omits_effort_when_model_has_no_allowed_supported_levels(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["reasoning_effort"]["reviewer"] = "high"
    monkeypatch.setattr(app, "_get_compact_task_summary", lambda role, prompt: "review")
    monkeypatch.setattr(
        cloud_routing,
        "discover_codex_models",
        lambda: _make_catalog(["xhigh"], default_level="xhigh"),
    )
    monkeypatch.setattr(
        model_router, "route_ollama_model_with_router", lambda *args, **kwargs: None
    )
    run_cli_mock = Mock(
        return_value=SimpleNamespace(returncode=0, stdout="ok", stderr="")
    )
    monkeypatch.setattr(backends, "run_model_cli", run_cli_mock)

    result = backends.call_codex(app, "review", role="reviewer", model="auto")

    assert result == "ok"
    cmd = run_cli_mock.call_args.args[0]
    assert "-m" in cmd and cmd[cmd.index("-m") + 1] == "gpt-6.1-sol"
    assert not any(arg.startswith("model_reasoning_effort=") for arg in cmd)


def test_call_codex_explicit_model_omits_effort_when_role_effort_is_unset(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["reasoning_effort"].pop("reviewer", None)
    select_mock = Mock(side_effect=AssertionError("select_codex_model must not run"))
    run_cli_mock = Mock(
        return_value=SimpleNamespace(returncode=0, stdout="ok", stderr="")
    )
    monkeypatch.setattr(cloud_routing, "select_codex_model", select_mock)
    monkeypatch.setattr(backends, "run_model_cli", run_cli_mock)

    result = backends.call_codex(app, "review", role="reviewer", model="gpt-6.1-sol")

    assert result == "ok"
    select_mock.assert_not_called()
    cmd = run_cli_mock.call_args.args[0]
    assert cmd[cmd.index("-m") + 1] == "gpt-6.1-sol"
    assert not any(arg.startswith("model_reasoning_effort=") for arg in cmd)


def test_call_codex_omitted_model_uses_auto_discovery_and_refuses_implicit_default(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    monkeypatch.setattr(app, "get_active_model_for_role", lambda role, backend: None)
    monkeypatch.setattr(
        cloud_routing,
        "discover_codex_models",
        lambda: _make_catalog(["low"], slug="gpt-6-astra"),
    )
    run_cli_mock = Mock(side_effect=AssertionError("run_model_cli must not run"))
    monkeypatch.setattr(backends, "run_model_cli", run_cli_mock)

    with pytest.raises(ModelDiscoveryError) as captured:
        backends.call_codex(app, "review", role="reviewer", model=None)

    assert captured.value.kind == "policy_excluded"
    run_cli_mock.assert_not_called()


def test_parse_codex_catalog_drops_hidden_or_non_api_entries_before_selection(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    raw_catalog = json.dumps(
        {
            "models": [
                {
                    "slug": "gpt-6-hidden",
                    "visibility": "hidden",
                    "supported_in_api": True,
                },
                {
                    "slug": "gpt-6-no-api",
                    "visibility": "list",
                    "supported_in_api": False,
                },
                {
                    "slug": "gpt-6-api-only-sol",
                    "visibility": "list",
                    "supported_in_api": True,
                    "supported_reasoning_levels": [{"effort": "medium"}],
                },
            ]
        }
    )
    monkeypatch.setattr(cloud_routing, "_codex_catalog_cache", None)
    monkeypatch.setattr(cloud_routing, "_catalog_failures", {})
    monkeypatch.setattr(
        cloud_routing.subprocess,
        "run",
        Mock(return_value=SimpleNamespace(returncode=0, stdout=raw_catalog, stderr="")),
    )
    monkeypatch.setattr(app, "_get_compact_task_summary", lambda role, prompt: "task")
    seen_candidates: list[list[str]] = []

    def capture_router(orchestrator, role, candidates, summary, **kwargs):
        seen_candidates.append(list(candidates))
        return None

    monkeypatch.setattr(model_router, "route_ollama_model_with_router", capture_router)

    model, effort = cloud_routing.select_codex_model(app, "reviewer", "task")
    assert (model, effort) == ("gpt-6-api-only-sol", "medium")
    assert seen_candidates == [["gpt-6-api-only-sol"]]

    with pytest.raises(ModelDiscoveryError) as captured:
        cloud_routing.select_codex_model(app, "developer_junior", "task")
    assert captured.value.kind == "policy_excluded"
