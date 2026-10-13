"""Deterministic evidence-source observability for Buddies reports."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EvidenceDiversity:
    by_kind: Mapping[str, int]
    by_basis: Mapping[str, int]
    by_reviewer: Mapping[str, Mapping[str, int]]
    shared_references: int

    @property
    def empty(self) -> bool:
        return not self.by_kind


def evidence_diversity(outputs: Sequence[tuple[str, Mapping[str, Any]]]) -> EvidenceDiversity:
    by_kind: Counter[str] = Counter()
    by_basis: Counter[str] = Counter()
    by_reviewer: dict[str, Counter[str]] = {}
    reference_reviewers: dict[tuple[str, str], set[str]] = {}
    for reviewer, payload in outputs:
        findings = payload.get("findings")
        if not isinstance(findings, Sequence) or isinstance(findings, str | bytes):
            continue
        reviewer_counts: Counter[str] = Counter()
        for finding in findings:
            sources = finding.get("evidence_sources") if isinstance(finding, Mapping) else None
            if not isinstance(sources, Sequence) or isinstance(sources, str | bytes):
                continue
            for source in sources:
                if not isinstance(source, Mapping):
                    continue
                kind = source.get("kind")
                basis = source.get("basis")
                if isinstance(kind, str):
                    by_kind[kind] += 1
                    reviewer_counts[kind] += 1
                    reference = source.get("reference")
                    if isinstance(reference, str) and reference.strip():
                        reference_reviewers.setdefault(
                            (kind, reference.replace("\\", "/").casefold()), set()
                        ).add(reviewer)
                if isinstance(basis, str):
                    by_basis[basis] += 1
        if reviewer_counts:
            by_reviewer[reviewer] = reviewer_counts
    return EvidenceDiversity(
        by_kind=dict(sorted(by_kind.items())),
        by_basis=dict(sorted(by_basis.items())),
        by_reviewer={
            reviewer: dict(sorted(counts.items()))
            for reviewer, counts in sorted(by_reviewer.items())
        },
        shared_references=sum(
            1 for reviewers in reference_reviewers.values() if len(reviewers) > 1
        ),
    )


def evidence_diversity_markdown(
    outputs: Sequence[tuple[str, Mapping[str, Any]]],
    display_name,
) -> list[str]:
    diversity = evidence_diversity(outputs)
    if diversity.empty:
        return []
    lines = [
        "## 🔎 Evidence provenance",
        "",
        "_Observed source mix; diversity is not a correctness score._",
        "",
        "**Basis** — "
        + " · ".join(f"{basis}: {count}" for basis, count in diversity.by_basis.items())
        + f" · shared references: {diversity.shared_references}",
        "",
        "| Reviewer | Sources |",
        "|---|---|",
    ]
    for reviewer, counts in diversity.by_reviewer.items():
        rendered = ", ".join(f"{kind}: {count}" for kind, count in counts.items())
        lines.append(f"| {display_name(reviewer)} | {rendered} |")
    lines.append("")
    return lines
