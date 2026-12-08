"""Check the delivery and telemetry docs against the real code."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orchestrator.core import telemetry
from orchestrator.core.cloud_routing import ModelDiscoveryError
from orchestrator.core.state import ResponseContractError

REPO_ROOT = Path(__file__).resolve().parent


def _row(first_cell, *parts):
    lines = REPO_ROOT.joinpath(*parts).read_text(encoding="utf-8").splitlines()
    [row] = [line for line in lines if line.startswith(f"| `{first_cell}`")]
    return [cell.strip() for cell in row.strip("|").split("|")]


def test_documented_run_id_example_is_one_the_program_can_record():
    example = json.loads(_row("run_id", "docs", "litellm-telemetry.md")[-1].strip("`"))
    app = SimpleNamespace(state={"run_id": example})

    assert telemetry.current_run_id(app) == example


@pytest.mark.parametrize(
    "error",
    [
        ModelDiscoveryError("agy", "timeout", "no models"),
        ResponseContractError("bad reply"),
        RuntimeError("quota exceeded"),
        RuntimeError("cancelled by owner"),
        TimeoutError("timed out"),
    ],
)
def test_recorded_error_category_is_documented(error):
    meaning = _row("error_category", "docs", "litellm-telemetry.md")[3]

    assert f"`{telemetry._error_category(error)}`" in meaning


def test_manual_limits_the_opt_out_to_runs_without_acceptance_criteria():
    purpose = _row("require_delivery_confirmation", "docs", "zh-TW", "軟體手冊.md")[-1]

    assert "沒有驗收條件" in purpose
    assert "merge" in purpose
