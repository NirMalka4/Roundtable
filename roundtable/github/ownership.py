"""Exact run, snapshot, scope, semantic identity and author ownership."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from html import escape

from roundtable.delivery import neutralize_fences
from roundtable.providers import ChangeRequestIdentity, RepositoryIdentity
from roundtable.types import REVIEW_SCOPE_KEY, ReviewScope, opaque_run_id, require_commit_id

from .identity import parse_change_request, parse_repository

_MARKER = re.compile(r"\A<!-- Roundtable-GitHub:v1:(\{[^\n]+\}) -->\n\n")
_RENDERER_MARKER = re.compile(r"<!-- (?:Roundtable|InspectorX-CLI):[^\n]* -->\s*")
BODY_LIMIT = 65536
_TRUNCATED = "\n\n*…comment truncated to fit the GitHub body limit.*"


def saved_pr(subject: dict, override: str | None = None) -> ChangeRequestIdentity:
    identity = parse_change_request(subject.get("prUrl", ""))
    if subject.get("mode") != "pr" or subject.get("provider") != "github" or identity is None:
        raise ValueError(
            "GitHub publication supports saved GitHub PR reviews only; requires a new PR review"
        )
    try:
        repository = RepositoryIdentity.from_dict(subject.get("providerRepository"))
        remote = parse_repository(subject.get("remoteUrl", ""))
    except (ValueError, TypeError):
        raise ValueError(
            "saved GitHub repository identity is incomplete; requires a new review"
        ) from None
    if (
        repository != identity.repository
        or remote is None
        or remote.locator != identity.repository.locator
        or subject.get("prId") != int(identity.locator)
    ):
        raise ValueError(
            "saved GitHub PR/repository identity is inconsistent; requires a new review"
        )
    if override:
        chosen = parse_change_request(override)
        if (
            chosen is None
            or chosen.repository.locator != identity.repository.locator
            or chosen.locator != identity.locator
        ):
            raise ValueError("--pr override must name the same GitHub repository and pull request")
    return identity


@dataclass(frozen=True)
class Ownership:
    pr: ChangeRequestIdentity
    target_sha: str
    source_sha: str
    scope: ReviewScope
    run_id: str
    author_id: int

    @classmethod
    def from_subject(
        cls, subject: dict, session_id: str, author_id: int, override: str | None = None
    ) -> Ownership:
        pr = saved_pr(subject, override)
        target, source = (
            require_commit_id(subject.get("targetSha")),
            require_commit_id(subject.get("sourceSha")),
        )
        if target != subject.get("baseSha"):
            raise ValueError("saved GitHub base/target snapshot disagree")
        raw_scope = subject.get(REVIEW_SCOPE_KEY)
        if not isinstance(raw_scope, dict):
            raise ValueError("GitHub publication requires saved review scope")
        scope = ReviewScope.from_dict(raw_scope)
        scope.validate_snapshot(target, source)
        if not session_id or type(author_id) is not int or author_id <= 0:
            raise ValueError(
                "publication requires saved run identity and authenticated GitHub author"
            )
        return cls(pr, target, source, scope, opaque_run_id(session_id), author_id)

    def envelope(self) -> dict:
        return {
            "provider": "github",
            "repository": self.pr.repository.locator,
            "pr": self.pr.locator,
            "targetSha": self.target_sha,
            "sourceSha": self.source_sha,
            REVIEW_SCOPE_KEY: self.scope.to_dict(),
            "runId": self.run_id,
            "authorId": self.author_id,
        }

    def coverage(self) -> str:
        assert self.pr.repository.canonical_url is not None
        base = self.pr.repository.canonical_url.removesuffix(".git")
        label = (
            "Incremental delta only; earlier changes were not re-reviewed"
            if self.scope.kind == "incremental"
            else "Full captured PR snapshot"
        )
        return (
            f"{label} · Target: [`{self.target_sha[:12]}`]({base}/commit/{self.target_sha})"
            f" · Base: [`{self.scope.effective_base_sha[:12]}`]({base}/commit/{self.scope.effective_base_sha})"
            f" → Source: [`{self.source_sha[:12]}`]({base}/commit/{self.source_sha})"
        )

    def wrap(
        self,
        content: str,
        identity: str,
        semantic_hash: str,
        *,
        collapse_title: str | None = None,
    ) -> str:
        content = neutralize_fences(_RENDERER_MARKER.sub("", content).strip())
        content = content.replace("<!-- Roundtable-GitHub:", "<!-- Roundtable-GitHub\u200b:")
        if (
            not identity
            or not semantic_hash
            or any(c in identity + semantic_hash for c in "\r\n")
            or "-->" in identity + semantic_hash
            or "<!-- Roundtable-GitHub:" in identity + semantic_hash
        ):
            raise ValueError("invalid GitHub publication semantic identity")
        # Reserve the entire ownership wrapper before bounding UTF-8 body bytes.
        facts = {
            **self.envelope(),
            "identity": identity,
            "semanticHash": semantic_hash,
            "bodySha256": "0" * 64,
        }
        prefix = (
            f"<details>\n<summary>{escape(collapse_title)}</summary>\n\n"
            if collapse_title is not None
            else ""
        )
        suffix = "\n\n</details>" if collapse_title is not None else ""
        header_size = len((self._header(facts) + prefix + suffix).encode("utf-8"))
        available = BODY_LIMIT - header_size
        if available < len(_TRUNCATED.encode()) + 10:
            raise ValueError("GitHub ownership exceeds body limit")
        if len(content.encode("utf-8")) > available:
            content = content.encode("utf-8")[: available - len(_TRUNCATED.encode()) - 16].decode(
                "utf-8", errors="ignore"
            )
            if content.count("```") % 2:
                content += "\n```"
            content += _TRUNCATED
        body = prefix + content + suffix
        facts["bodySha256"] = hashlib.sha256(body.encode()).hexdigest()
        return self._header(facts) + body

    @staticmethod
    def _header(facts: dict) -> str:
        return (
            "<!-- Roundtable-GitHub:v1:"
            + json.dumps(facts, sort_keys=True, separators=(",", ":"))
            + " -->\n\n"
        )

    def match(self, comment: dict, targets: dict[str, str]) -> str | None:
        author = comment.get("user")
        if (
            comment.get("in_reply_to_id") is not None
            or not isinstance(author, dict)
            or type(author.get("id")) is not int
            or author.get("id") != self.author_id
        ):
            return None
        body = comment.get("body")
        if not isinstance(body, str) or body.count("<!-- Roundtable-GitHub:") != 1:
            return None
        marker = _MARKER.match(body)
        if marker is None:
            return None
        try:
            facts = json.loads(marker[1])
        except ValueError:
            return None
        if not isinstance(facts, dict):
            return None
        expected_keys = set(self.envelope()) | {"identity", "semanticHash", "bodySha256"}
        if set(facts) != expected_keys or any(facts[k] != v for k, v in self.envelope().items()):
            return None
        identity, semantic = facts["identity"], facts["semanticHash"]
        if (
            not isinstance(identity, str)
            or identity not in targets
            or not isinstance(semantic, str)
            or targets[identity] != semantic
        ):
            return None
        if facts["bodySha256"] != hashlib.sha256(body[marker.end() :].encode()).hexdigest():
            return None
        return identity
