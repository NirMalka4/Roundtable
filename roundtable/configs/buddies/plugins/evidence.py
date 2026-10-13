"""Evidence provenance helpers shared by Buddies gates and projections."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from roundtable.persistence import execution_facts

REPOSITORY_KINDS = frozenset({"repository_code", "repository_test", "repository_doc"})
RETRIEVED_KINDS = frozenset(
    {
        "pull_request",
        "history",
        "work_item",
        "wiki",
        "dependency_graph",
        "external_documentation",
    }
)

_ANCHOR_SOURCE_KIND = {
    "code": "repository_code",
    "doc": "repository_doc",
    "pr": "pull_request",
    "work-item": "work_item",
    "wiki": "wiki",
    "dependency-graph": "dependency_graph",
}


def normalized_reference(value: Any) -> str:
    return str(value or "").strip().replace("\\", "/").casefold()


def evidence_sources(finding: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    raw = finding.get("evidence_sources")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes):
        return ()
    return tuple(item for item in raw if isinstance(item, Mapping))


def execution_sources(finding: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    return tuple(
        source for source in evidence_sources(finding) if source.get("kind") == "execution"
    )


def _execution_summary(call: Mapping[str, Any]) -> Mapping[str, Any]:
    retained = call.get("execution")
    if isinstance(retained, Mapping):
        return retained
    name = call.get("name")
    return execution_facts(name, call.get("args")) if isinstance(name, str) else {}


def execution_source_matches_call(source: Mapping[str, Any], call: Mapping[str, Any]) -> bool:
    if call.get("ok") is not True:
        return False
    summary = _execution_summary(call)
    if summary.get("operation") != source.get("operation"):
        return False
    reference = normalized_reference(source.get("reference"))
    targets = summary.get("targets")
    if not reference or not isinstance(targets, Sequence) or isinstance(targets, str | bytes):
        return False
    for target in targets:
        normalized = normalized_reference(target)
        if normalized == reference or normalized.endswith(f"/{reference}"):
            return True
    return False


def matching_execution_calls(
    source: Mapping[str, Any], calls: Any
) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(calls, Sequence) or isinstance(calls, str | bytes):
        return ()
    return tuple(
        call
        for call in calls
        if isinstance(call, Mapping) and execution_source_matches_call(source, call)
    )


def verified_execution(source: Mapping[str, Any], calls: Any) -> dict[str, Any] | None:
    matches = matching_execution_calls(source, calls)
    if len(matches) != 1:
        return None
    call = matches[0]
    call_ref = call.get("callRef")
    if not isinstance(call_ref, str):
        return None
    result: dict[str, Any] = {
        "execution_ref": call_ref,
        "tool": str(call.get("name") or ""),
        "status": "succeeded",
    }
    exit_code = call.get("exitCode")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        result["exit_code"] = exit_code
    return result


def source_matches_anchor(source: Mapping[str, Any], anchor: Mapping[str, Any]) -> bool:
    kind = source.get("kind")
    anchor_source = anchor.get("source")
    anchor_kind = _ANCHOR_SOURCE_KIND.get(anchor_source) if isinstance(anchor_source, str) else None
    if kind in REPOSITORY_KINDS:
        anchor_ref = anchor.get("filePath")
        return normalized_reference(source.get("reference")) == normalized_reference(anchor_ref)
    if kind != anchor_kind:
        return False
    reference = normalized_reference(source.get("reference"))
    excerpt = normalized_reference(anchor.get("excerpt"))
    return bool(reference and excerpt and (reference in excerpt or excerpt in reference))
