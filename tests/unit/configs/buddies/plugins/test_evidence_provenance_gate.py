"""Per-finding source declarations resolve to inspected or retrieved evidence."""

from __future__ import annotations

from roundtable.configs.buddies.plugins.gates import evidence_provenance_gate
from roundtable.validation.gate_kit import GateRequest


def _run(finding: dict, calls=None) -> list[str]:
    request = GateRequest(
        "reviewer",
        {"findings": [finding]},
        {"tool_calls": calls or []},
        requires=["findings[].evidence_sources"],
    )
    return [diagnostic.path for diagnostic in evidence_provenance_gate(request)]


def test_repository_source_must_resolve_to_an_anchor() -> None:
    finding = {
        "anchors": [{"filePath": "src/a.py"}],
        "evidence_sources": [
            {"kind": "repository_code", "basis": "inspected", "reference": "src/b.py"}
        ],
    }
    assert _run(finding) == ["findings[0].evidence_sources[0].reference"]


def test_north_star_external_anchor_preserves_provider_neutral_reference() -> None:
    finding = {
        "anchors": [
            {
                "source": "work-item",
                "filePath": None,
                "excerpt": "AB#41207 -- latency budget",
            }
        ],
        "evidence_sources": [{"kind": "work_item", "basis": "retrieved", "reference": "AB#41207"}],
    }
    assert _run(finding) == []


def test_retrieved_source_may_bind_to_successful_tool_call() -> None:
    finding = {
        "anchors": [{"filePath": "src/a.py"}],
        "evidence_sources": [
            {
                "kind": "external_documentation",
                "basis": "retrieved",
                "reference": "example API",
            }
        ],
    }
    calls = [
        {
            "name": "web_fetch",
            "args": {"url": "https://docs.example.test/example API"},
            "ok": True,
        }
    ]
    assert _run(finding, calls) == []
