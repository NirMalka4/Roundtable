"""Judge evidence resolves to changed files or retained reviewer provenance."""

from __future__ import annotations

import json

from roundtable.configs.buddies.plugins.gates import source_aware_evidence_gate
from roundtable.validation.gate_kit import GateRequest


def _reviewer_input() -> str:
    payload = {
        "findings": [
            {
                "evidence_sources": [
                    {
                        "kind": "work_item",
                        "basis": "retrieved",
                        "reference": "AB#41207",
                    },
                    {
                        "kind": "execution",
                        "basis": "executed",
                        "reference": "tests/unit/test_auth.py",
                        "operation": "test",
                        "verified_execution": {
                            "execution_ref": "call-001",
                            "tool": "powershell",
                            "status": "succeeded",
                            "exit_code": 0,
                        },
                    },
                ]
            }
        ]
    }
    return f"### Red-Green [AVAILABLE]\n\n```json\n{json.dumps(payload)}\n```"


def _run(evidence: list[dict], *, changed_files=None, upstream=True) -> list[str]:
    claim = {"evidence": evidence}
    context = {
        "changed_files": changed_files or [],
        "upstream_responses": {"AdjudicationInputs": _reviewer_input()} if upstream else {},
        "tool_calls": [],
    }
    request = GateRequest(
        "Judge",
        {"claims": [claim]},
        context,
        requires=["claims[].evidence[].reference"],
    )
    return [diagnostic.path for diagnostic in source_aware_evidence_gate(request)]


def test_repository_evidence_in_changed_file_is_grounded() -> None:
    evidence = [
        {
            "source": "repository",
            "reference": "src/a.py",
            "observation": "changed",
            "role": "defect",
        }
    ]
    assert _run(evidence, changed_files=["src/a.py"]) == []


def test_non_repository_evidence_resolves_to_reviewer_provenance() -> None:
    evidence = [
        {
            "source": "work_item",
            "reference": "AB#41207",
            "observation": "defines the latency budget",
            "role": "verification",
        }
    ]
    assert _run(evidence) == []


def test_execution_evidence_requires_exact_verified_metadata() -> None:
    evidence = [
        {
            "source": "execution",
            "reference": "tests/unit/test_auth.py",
            "execution_ref": "call-001",
            "operation": "test",
            "tool": "powershell",
            "status": "succeeded",
            "exit_code": 0,
            "observation": "the target passed",
            "role": "verification",
        }
    ]
    assert _run(evidence) == []
    evidence[0]["execution_ref"] = "call-002"
    assert _run(evidence) == ["claims[0].evidence[0].reference"]


def test_unretained_external_reference_is_flagged() -> None:
    evidence = [
        {
            "source": "wiki",
            "reference": "Private page",
            "observation": "claims a boundary",
            "role": "verification",
        }
    ]
    assert _run(evidence, upstream=False) == ["claims[0].evidence[0].reference"]
