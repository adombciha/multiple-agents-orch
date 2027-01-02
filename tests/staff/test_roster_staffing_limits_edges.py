import pytest

from orchestrator.staff import roster


def _roles(orchestrator):
    return roster.snapshot(orchestrator)["available_roles"]


def test_roster_snapshot_default_limits_list_every_level(initialized_orchestrator):
    roles = _roles(initialized_orchestrator)

    for prefix in ("developer", "qa"):
        for level in ("senior", "middle", "junior"):
            assert f"{prefix}_{level}" in roles


def test_roster_snapshot_drops_role_when_all_limits_are_zero(initialized_orchestrator):
    initialized_orchestrator.config["staffing_limits"]["qa"] = {
        "senior": 0,
        "middle": 0,
        "junior": 0,
    }

    roles = _roles(initialized_orchestrator)

    assert not [r for r in roles if r.startswith("qa_")]
    assert "developer_senior" in roles


@pytest.mark.parametrize("bad", [None, "many", [1, 2], 3])
def test_roster_snapshot_treats_non_dict_role_limits_as_zero(
    initialized_orchestrator, bad
):
    initialized_orchestrator.config["staffing_limits"]["qa"] = bad

    roles = _roles(initialized_orchestrator)

    assert not [r for r in roles if r.startswith("qa_")]


@pytest.mark.parametrize("bad", [None, [], "x", -1, "-2", 0.0])
def test_roster_snapshot_treats_invalid_or_negative_level_limit_as_zero(
    initialized_orchestrator, bad
):
    initialized_orchestrator.config["staffing_limits"]["rd"]["junior"] = bad

    assert "developer_junior" not in _roles(initialized_orchestrator)


def test_roster_snapshot_accepts_numeric_string_limit(initialized_orchestrator):
    initialized_orchestrator.config["staffing_limits"]["rd"]["junior"] = "2"

    assert "developer_junior" in _roles(initialized_orchestrator)


def test_roster_snapshot_without_staffing_limits_key_does_not_crash(
    initialized_orchestrator,
):
    initialized_orchestrator.config.pop("staffing_limits", None)

    roles = _roles(initialized_orchestrator)

    assert not [r for r in roles if r.startswith(("developer_", "qa_"))]
