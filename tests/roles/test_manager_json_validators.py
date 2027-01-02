import json
from unittest.mock import Mock

import pytest

from orchestrator.backends import model_calls, vendor_quota
from orchestrator.roles import manager

REQUIREMENTS = {
    "project_overview": "Market study",
    "functional_requirements": ["Analyze market trends"],
    "technical_specifications": [],
    "scope_boundaries": ["Research only"],
}


@pytest.mark.parametrize(
    "response, accepted",
    [
        ('{"use_sales": false}', True),
        ('{"use_sales": true}', True),
        ("true", False),
        ("null", False),
        ('[{"use_sales": false}]', False),
        ('{"use_sales": "false"}', False),
        ("{}", False),
        ("not json", False),
    ],
)
def test_sales_selection_validator_requires_boolean_use_sales(response, accepted):
    assert manager.is_sales_selection_response(response) is accepted


def tracks_json(*tracks):
    return json.dumps({"tracks": list(tracks)})


@pytest.mark.parametrize(
    "response, accepted",
    [
        (tracks_json(), True),
        (
            tracks_json({"role": "sales", "focus": "m"}, {"role": "ra", "focus": "r"}),
            True,
        ),
        ('[{"role": "ra", "focus": "m"}]', False),
        ('{"tracks": ["ra"]}', False),
        ('{"tracks": "ra"}', False),
        (tracks_json({"role": "pm", "focus": "x"}), False),
        (tracks_json({"role": ["ra"], "focus": "x"}), False),
        (tracks_json({"role": "ra"}), False),
        (tracks_json({"role": "ra", "focus": 3}), False),
        (tracks_json(*[{"role": "ra", "focus": "m"}] * 4), False),
        ("true", False),
        ("{}", False),
    ],
)
def test_research_tracks_validator_matches_schema(response, accepted):
    assert manager.is_research_tracks_response(response) is accepted


@pytest.mark.parametrize(
    "data", [list(REQUIREMENTS), " ".join(REQUIREMENTS)], ids=["list", "string"]
)
def test_requirements_validator_rejects_non_object_json(data):
    assert not manager.is_requirements_json_response(json.dumps(data))


@pytest.mark.parametrize(
    "sales_reply, tracks_reply",
    [
        ("true", '{"tracks": []}'),
        ('{"use_sales": false}', '[{"role": "ra", "focus": "m"}]'),
        ('{"use_sales": "false"}', '{"tracks": []}'),
    ],
    ids=["sales-not-object", "tracks-not-object", "use-sales-string"],
)
def test_research_planning_pauses_on_contract_for_non_object_manager_json(
    initialized_orchestrator, monkeypatch, sales_reply, tracks_reply
):
    app = initialized_orchestrator
    app.state.update(
        state="PLANNING", workflow_mode="research", research_roles=["sales", "ra"]
    )
    app.save_state()
    app.request_path.write_text("Research market trends", encoding="utf-8")
    app.setup_worktree = Mock()
    monkeypatch.setattr(
        "orchestrator.core.state.subprocess.run",
        Mock(return_value=Mock(returncode=1, stdout="", stderr="")),
    )
    app.config["ollama_router_enabled"] = False
    app.config["role_model_routes"]["manager"] = [["codex", "auto"]]
    app.config["role_model_routes"]["sales"] = [["codex", "auto"]]
    app.config_path.write_text(json.dumps(app.config), encoding="utf-8")
    monkeypatch.setattr(vendor_quota, "backend_available", Mock(return_value=True))
    replies = [sales_reply, json.dumps(REQUIREMENTS), tracks_reply]
    roles = []

    def fake_codex(*args, **kwargs):
        role = kwargs["role"]
        roles.append(role)
        return replies.pop(0) if role == "manager" else "notes"

    monkeypatch.setitem(model_calls.ADAPTERS, "codex", fake_codex)

    app.run_to_end()

    state = json.loads((app.workspace / ".ai-company" / "state.json").read_text())
    assert state["state"] == "WAITING_FOR_OWNER"
    assert state["resume_state"] == "PLANNING"
    assert "contract" in state["human_review_details"]
    assert "ValueError" not in state["human_review_details"]
    assert "AttributeError" not in state["human_review_details"]
    assert "sales" not in roles
    assert not state.get("specialists")
