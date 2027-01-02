"""Documentation and behavior checks for Codex auto selection and reasoning_effort (#91)."""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from orchestrator.backends import backends, cloud_routing, model_router
from orchestrator.backends.cloud_routing import ModelDiscoveryError
from orchestrator.core.config import DEFAULT_CONFIG
from tests.helpers.paths import REPO_ROOT
from verify_alignment import READMES, check_readmes

STALE_CLAIMS = {
    "README.md": "lets the installed Codex CLI select its recommended model",
    "README_zh-TW.md": "交由已安裝的 Codex CLI 選擇推薦模型",
    "README_zh-CN.md": "使用 CLI 当前推荐模型",
    "README_ja.md": "CLI の推奨モデルを使用します",
    "README_ru.md": "uses the installed CLI's recommended model",
}

AUTO_SECTION_HEADINGS = {
    "README.md": "## Automatic model selection",
    "README_zh-TW.md": "## 自動選型說明",
    "README_zh-CN.md": "## 自动选择模型",
    "README_ja.md": "## 自動モデル選択",
    "README_ru.md": "## Automatic model selection",
}


def _auto_section_before_dynamic_routing(text: str, heading: str) -> str:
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


def test_all_five_readmes_do_not_claim_codex_cli_picks_recommended_model():
    assert set(READMES) == set(STALE_CLAIMS)
    assert set(READMES) == set(AUTO_SECTION_HEADINGS)

    for name in READMES:
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert STALE_CLAIMS[name] not in text, f"Stale claim still present in {name}"

        auto_section = _auto_section_before_dynamic_routing(
            text, AUTO_SECTION_HEADINGS[name]
        )
        assert (
            "codex debug models" in auto_section
        ), f"{name} automatic-model-selection section must mention `codex debug models`"
        assert (
            "reasoning_effort" in auto_section
        ), f"{name} automatic-model-selection section must mention `reasoning_effort`"


def test_all_five_readmes_pass_alignment():
    assert check_readmes(REPO_ROOT) == []


def test_manual_documents_codex_auto_and_reasoning_effort_precedence():
    manual = (REPO_ROOT / "docs" / "zh-TW" / "軟體手冊.md").read_text(encoding="utf-8")
    rows = [
        line
        for line in manual.splitlines()
        if re.match(r"^\|\s*`reasoning_effort`\s*\|", line)
    ]
    assert len(rows) == 1, "Expected one `reasoning_effort` row in manual config table"
    row = rows[0]
    for token in ("Codex", "auto", "router", "備用"):
        assert token in row, f"Expected `{token}` in manual reasoning_effort row"

    start = manual.index("## 設定")
    end = manual.index("## 本機模型升級", start)
    settings_section = manual[start:end]

    for token in (
        "codex debug models",
        "default_reasoning_level",
        "隱含預設",
        "明確指定",
    ):
        assert (
            token in settings_section
        ), f"Expected `{token}` in manual settings section"

    for role, default_value in DEFAULT_CONFIG["reasoning_effort"].items():
        assert f"`{role}`" in row, f"Missing default role `{role}` in manual row"
        assert (
            f"`{default_value}`" in row
        ), f"Missing default effort `{default_value}` for `{role}` in manual row"


def test_guide_and_workflow_fsm_document_reasoning_effort_precedence():
    guide = (REPO_ROOT / "docs" / "zh-TW" / "操作說明.md").read_text(encoding="utf-8")
    assert "codex debug models" in guide
    assert "reasoning_effort" in guide

    fsm_doc = (REPO_ROOT / "docs" / "workflow-fsm.md").read_text(encoding="utf-8")
    assert "reasoning_effort" in fsm_doc


@pytest.mark.parametrize(
    (
        "supported_levels",
        "default_level",
        "configured_effort",
        "router_efforts",
        "expected_effort",
        "expected_router_calls",
    ),
    [
        # Router ranks efforts and overrides config.json's reasoning_effort.
        (
            ["low", "medium", "high"],
            "medium",
            "high",
            ["low", "medium", "high"],
            "low",
            2,
        ),
        # Router gives no valid ranking -> falls back to configured reasoning_effort if supported.
        (["low", "medium", "high"], "medium", "high", None, "high", 2),
        # Router gives no valid ranking and config effort is unset -> model default_reasoning_level.
        (["low", "medium", "high"], "medium", None, None, "medium", 2),
        # Router gives no valid ranking and config effort is unsupported -> model default_reasoning_level.
        (["low", "medium", "high"], "medium", "xhigh", None, "medium", 2),
        # Router gives no valid ranking and both config/default are unsupported/missing -> first supported.
        (["low", "high"], "xhigh", None, None, "low", 2),
        # Single supported level -> used directly without calling router for efforts.
        (["medium"], "low", "high", None, "medium", 1),
        # Zero supported levels in {low, medium, high} -> returns effort=None.
        (["xhigh"], "xhigh", "high", None, None, 1),
    ],
)
def test_codex_auto_effort_precedence_matches_documentation(
    initialized_orchestrator,
    monkeypatch,
    supported_levels,
    default_level,
    configured_effort,
    router_efforts,
    expected_effort,
    expected_router_calls,
):
    app = initialized_orchestrator
    if configured_effort is None:
        app.config["reasoning_effort"].pop("reviewer", None)
    else:
        app.config["reasoning_effort"]["reviewer"] = configured_effort

    monkeypatch.setattr(app, "_get_compact_task_summary", lambda role, prompt: "review")
    monkeypatch.setattr(
        cloud_routing,
        "discover_codex_models",
        lambda: _make_catalog(supported_levels, default_level=default_level),
    )

    router_calls: list[list[str]] = []

    def fake_router(orchestrator, role, candidates, summary, **kwargs):
        router_calls.append(list(candidates))
        if len(router_calls) == 1:
            return ["gpt-6.1-sol"]
        return router_efforts

    monkeypatch.setattr(model_router, "route_ollama_model_with_router", fake_router)

    model, effort = cloud_routing.select_codex_model(app, "reviewer", "review code")

    assert model == "gpt-6.1-sol"
    assert effort == expected_effort
    assert len(router_calls) == expected_router_calls


def test_explicit_codex_model_uses_configured_reasoning_effort_directly(
    initialized_orchestrator, monkeypatch
):
    app = initialized_orchestrator
    app.config["reasoning_effort"]["reviewer"] = "high"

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
    model_index = cmd.index("-m")
    assert cmd[model_index + 1] == "gpt-6.1-sol"
    assert "model_reasoning_effort='high'" in cmd


@pytest.mark.parametrize(
    "discovery_result",
    [
        ModelDiscoveryError("codex", "exit", "failed"),
        {},
    ],
)
def test_codex_auto_refuses_implicit_cli_default_on_discovery_failure_or_empty_catalog(
    initialized_orchestrator, monkeypatch, discovery_result
):
    app = initialized_orchestrator
    run_cli_mock = Mock(side_effect=AssertionError("run_model_cli must not run"))
    monkeypatch.setattr(backends, "run_model_cli", run_cli_mock)

    def fake_discover():
        if isinstance(discovery_result, Exception):
            raise discovery_result
        return discovery_result

    monkeypatch.setattr(cloud_routing, "discover_codex_models", fake_discover)

    with pytest.raises(ModelDiscoveryError):
        backends.call_codex(app, "review", role="reviewer", model="auto")

    run_cli_mock.assert_not_called()
