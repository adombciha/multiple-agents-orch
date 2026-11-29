"""Each skill bundle ships its own copy of shared scripts; the copies must not drift."""

from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def test_same_named_skill_scripts_are_byte_identical():
    groups = defaultdict(list)
    for script in sorted((ROOT / "ai_skills").glob("*/*/scripts/*.py")):
        groups[script.name].append(script)

    assert groups, "no ai_skills scripts found"
    for name, copies in groups.items():
        reference = copies[0].read_bytes()
        drifted = [
            str(copy.relative_to(ROOT))
            for copy in copies[1:]
            if copy.read_bytes() != reference
        ]
        assert (
            not drifted
        ), f"{name} differs from {copies[0].relative_to(ROOT)}: {drifted}"
