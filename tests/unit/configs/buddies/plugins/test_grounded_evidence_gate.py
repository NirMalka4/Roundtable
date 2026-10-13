"""Repository Judge evidence remains change-grounded under the source-aware gate."""

from __future__ import annotations

from pathlib import Path

import yaml

import roundtable.configs.buddies as buddies_pkg
from roundtable.configs.buddies.plugins.gates import source_aware_evidence_gate
from roundtable.validation.gate_kit import GateRequest

_GATES = yaml.safe_load(
    (Path(buddies_pkg.__file__).parent / "gates.yaml").read_text(encoding="utf-8")
)["gates"]["grounded_evidence"]
_REQUIRES = tuple(_GATES["requires"])


def _paths(output: dict, changed: list[str]) -> list[str]:
    request = GateRequest(
        "Judge",
        output,
        {"changed_files": changed, "upstream_responses": {}, "tool_calls": []},
        requires=_REQUIRES,
    )
    return [d.path for d in source_aware_evidence_gate(request)]


def _claim(*files: str) -> dict:
    return {
        "claims": [
            {
                "evidence": [
                    {
                        "source": "repository",
                        "reference": f,
                        "observation": "x",
                        "role": "defect",
                    }
                    for f in files
                ]
            }
        ]
    }


def test_bundle_points_the_gate_at_claim_evidence() -> None:
    assert _GATES["fn"] == "source_aware_evidence"
    assert _REQUIRES == (
        "claims[].evidence[].reference",
        "claims[].counter_evidence[].reference",
    )


def test_citation_in_the_change_is_grounded() -> None:
    assert _paths(_claim("src/a.cs"), ["src/a.cs"]) == []


def test_citation_outside_the_change_is_flagged() -> None:
    assert _paths(_claim("src/a.cs", "ghost/b.cs"), ["src/a.cs"]) == [
        "claims[0].evidence[1].reference"
    ]


def test_advisory_so_an_offdiff_verification_can_still_publish() -> None:
    """A Judge check of an unchanged caller is legitimate, so this must not block."""
    assert _GATES["default_level"] == "warn"


def test_no_changed_files_makes_grounding_unverifiable_not_wrong() -> None:
    assert _paths(_claim("ghost/b.cs"), []) == []
