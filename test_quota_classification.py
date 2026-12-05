import pytest

from orchestrator.core import backends, telemetry
from orchestrator.core.state import (
    DeveloperContractRetryExhausted,
    ResponseContractError,
)

_DIAGNOSTIC = ".ai-company/diagnostics/agy-contract-"


@pytest.mark.parametrize(
    "error",
    [
        ResponseContractError(
            "agy CLI output contract failed: SUCCESS with an empty final response "
            f"Diagnostic saved to /tmp/pytest-of-u/pytest-7/t0/{_DIAGNOSTIC}a429bcde.json"
        ),
        ResponseContractError(
            "agy CLI output contract failed: SUCCESS with an empty final response "
            f"Diagnostic saved to /tmp/pytest-of-u/pytest-429/t0/{_DIAGNOSTIC}x.json"
        ),
        ResponseContractError(
            "Developer response failed the contract. "
            f"Diagnostic saved to /home/u/quota-tool/{_DIAGNOSTIC}x.json"
        ),
        ResponseContractError("model output mentioned rate limit handling"),
        DeveloperContractRetryExhausted("model output mentioned quota 429"),
    ],
)
def test_contract_error_with_quota_like_path_is_contract(error):
    assert telemetry._error_category(error) == "contract"
    assert backends.quota_exhausted(error) is False


# Messages naming a .json file hit the existing "json" -> contract text heuristic.
@pytest.mark.parametrize(
    "message, category",
    [
        ("agy CLI failed with code 1: see /tmp/run-4290/agy.log", "RuntimeError"),
        ("request a429bcde failed", "RuntimeError"),
        ("wrote /tmp/pytest-429/out.json", "contract"),
        ("used 1429 tokens", "RuntimeError"),
        ("saved 429.json", "contract"),
    ],
)
def test_number_429_inside_path_or_id_is_not_quota(message, category):
    error = RuntimeError(message)
    assert backends.quota_exhausted(error) is False
    assert telemetry._error_category(error) == category


@pytest.mark.parametrize(
    "message",
    [
        "429 quota exceeded",
        "HTTP 429 Too Many Requests",
        "unexpected status 429",
        "Error code: 429 - RESOURCE_EXHAUSTED",
        '{"code": 429, "status": "RESOURCE_EXHAUSTED"}',
        "server returned 429.",
        "403 personal-team-blocked:spending-limit",
        "insufficient credit",
    ],
)
def test_real_quota_errors_stay_quota(message):
    error = RuntimeError(message)
    assert backends.quota_exhausted(error) is True
    assert telemetry._error_category(error) == "quota"
