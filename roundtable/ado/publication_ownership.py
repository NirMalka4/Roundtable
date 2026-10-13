"""Adapter-owned snapshot/run identities, independent of finding semantic hashes."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal

from roundtable.ado_client import build_ado_base_url, encode_segment
from roundtable.inputs import PrReference
from roundtable.types import REVIEW_SCOPE_KEY, ReviewScope, opaque_run_id

_ENVELOPE = re.compile(r"<!-- Roundtable-Publication:v1:(\{[^\n]*\}) -->")
_WATERMARK = re.compile(r"<!-- (?:Roundtable|InspectorX-CLI):[^\n]+?:H=[0-9a-f]+ -->")


def canonical_pr_identity(pr: PrReference) -> tuple[str, str, str, str, int]:
    host = (pr.host or "dev.azure.com").lower()
    if host == f"{pr.org.lower()}.visualstudio.com":
        host = "dev.azure.com"
    return (
        host,
        pr.org.lower(),
        pr.project.lower(),
        pr.repo_name.lower(),
        pr.pr_id,
    )


def validated_subject_scope(subject: dict, *, target_key: str) -> tuple[ReviewScope, str, str]:
    """Validate saved scope against the caller's actual target endpoint."""
    try:
        raw_scope = subject.get(REVIEW_SCOPE_KEY)
        target, source = subject.get(target_key), subject.get("sourceSha")
        if (
            not isinstance(raw_scope, dict)
            or not isinstance(target, str)
            or not isinstance(source, str)
        ):
            raise ValueError("missing scope or snapshot coordinates")
        scope = ReviewScope.from_dict(raw_scope)
        scope.validate_snapshot(target, source)
    except (ValueError, TypeError) as err:
        raise ValueError(
            "Publication requires trustworthy scope-pinned snapshot provenance; "
            "this session requires a new review."
        ) from err
    return scope, target, source


@dataclass(frozen=True)
class PublicationOwnership:
    pr: PrReference
    target_sha: str
    source_sha: str
    scope: ReviewScope
    run_id: str
    review_mode: Literal["pr", "branch"] = "pr"

    @classmethod
    def from_subject(
        cls, pr: PrReference, subject: dict, saved_session_id: str
    ) -> PublicationOwnership:
        if not saved_session_id:
            raise ValueError("Publication ownership requires a saved session identity.")
        mode = subject.get("mode", "pr" if subject.get("prId") is not None else "branch")
        if mode not in ("pr", "branch"):
            raise ValueError("Unsupported saved review mode; requires a new review.")
        review_mode: Literal["pr", "branch"] = "pr" if mode == "pr" else "branch"
        scope, target, source = validated_subject_scope(
            subject, target_key="baseSha" if review_mode == "pr" else "targetSha"
        )
        if review_mode == "pr" and "targetSha" in subject and subject["targetSha"] != target:
            raise ValueError(
                "PR targetSha must equal the saved baseSha snapshot; requires a new review."
            )
        return cls(pr, target, source, scope, opaque_run_id(saved_session_id), review_mode)

    def to_dict(self) -> dict:
        return {
            "pr": list(canonical_pr_identity(self.pr)),
            "targetSha": self.target_sha,
            "sourceSha": self.source_sha,
            REVIEW_SCOPE_KEY: self.scope.to_dict(),
            "runId": self.run_id,
            "reviewMode": self.review_mode,
        }

    def publication_hash(self, semantic_hash: str) -> str:
        payload = {**self.to_dict(), "semanticHash": semantic_hash}
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def wrap(self, content: str, identity: str, semantic_hash: str) -> tuple[str, str]:
        publication_hash = self.publication_hash(semantic_hash)
        # Renderer watermarks describe semantic findings, not publication ownership.
        content = _WATERMARK.sub("", _ENVELOPE.sub("", content)).lstrip()
        envelope = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        header = (
            f"<!-- Roundtable:{identity}:H={publication_hash} -->\n"
            f"<!-- Roundtable-Publication:v1:{envelope} -->\n\n"
        )
        return header + content, publication_hash

    def reviewed_changes(self) -> str:
        base = self._commit_link(self.scope.effective_base_sha)
        source = self._commit_link(self.source_sha)
        suffix = " · Since previous review" if self.scope.kind == "incremental" else ""
        return f"Reviewed changes · Base: {base} → Source: {source}{suffix}"

    def _commit_link(self, sha: str) -> str:
        base = build_ado_base_url(self.pr.host or "dev.azure.com", self.pr.org)
        url = (
            f"{base}/{encode_segment(self.pr.project)}/_git/"
            f"{encode_segment(self.pr.repo_name)}/commit/{sha}"
        )
        return f"[`{sha[:12]}`]({url})"


def publication_envelope(content: str) -> dict | None:
    matches = _ENVELOPE.findall(content)
    if len(matches) != 1:
        return None
    try:
        value = json.loads(matches[0])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def has_publication_envelope(content: str) -> bool:
    # Malformed/duplicated envelopes must not fall back to legacy ownership.
    return "<!-- Roundtable-Publication:" in content


def legacy_session_owned(content: str, references: tuple[str, ...]) -> bool:
    """Only renderer-authored session footers prove legacy finding ownership."""
    return any(
        re.search(rf"<sub>[^<\n]* · {re.escape(reference)}(?: · [^<\n]*)?</sub>", content)
        or re.search(rf"<code>{re.escape(reference)}(?:/agents/[^<]*)?</code>", content)
        for reference in references
    )
