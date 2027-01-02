import pytest

from orchestrator.backends import cloud_routing


@pytest.mark.parametrize(
    "model",
    [
        "GEMINI-4-NEON-XHIGH",
        "Claude-FABLE-5-2",
        "gemini_pro_orchestrator",
        "GPT 6 (xHigh)",
    ],
)
def test_prohibited_words_match_case_and_separator_insensitively(model):
    assert cloud_routing.cloud_model_allowed(model) is False


@pytest.mark.parametrize(
    "model", ["gemini-4-neon-high", "gemini-4-neon-medium", "gpt-6-sol"]
)
def test_high_effort_variants_stay_allowed(model):
    assert cloud_routing.cloud_model_allowed(model) is True
