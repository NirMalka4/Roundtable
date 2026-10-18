"""GitHub repository identity and optional PR metadata capability."""

from __future__ import annotations

from urllib.parse import quote

from roundtable.providers import ChangeRequestIdentity, ChangeRequestMetadata
from roundtable.types import require_commit_id

from .client import GitHubClient, GitHubError
from .identity import api_path, parse_change_request, parse_repository


class GitHubProvider:
    id = "github"

    def __init__(self, client: GitHubClient | None = None) -> None:
        self.client = client or GitHubClient()

    parse_repository = staticmethod(parse_repository)
    parse_change_request = staticmethod(parse_change_request)

    def canonicalize_remote(self, remote_url: str) -> str | None:
        identity = parse_repository(remote_url)
        return f"github.com/{identity.locator}" if identity else None

    def fetch_metadata(self, identity: ChangeRequestIdentity) -> ChangeRequestMetadata:
        metadata = metadata_from_body(self.client.get(api_path(identity)), identity)
        metadata.target_commit_sha = read_live_target(self.client, identity, metadata)
        return metadata


def read_live_target(
    client: GitHubClient, identity: ChangeRequestIdentity, metadata: ChangeRequestMetadata
) -> str:
    # PR base.sha can remain historical after target-only pushes.
    path = f"/repos/{identity.repository.locator}/git/ref/heads/" + quote(
        metadata.target_branch, safe=""
    )
    try:
        reference = client.get(path)
    except GitHubError as err:
        raise GitHubError(
            f"Cannot verify live GitHub target ref; {err}", status=err.status
        ) from None
    try:
        if (
            reference["ref"] != f"refs/heads/{metadata.target_branch}"
            or reference["object"]["type"] != "commit"
        ):
            raise ValueError
        return require_commit_id(reference["object"]["sha"])
    except (KeyError, TypeError, ValueError):
        raise GitHubError("Cannot verify snapshot: invalid live GitHub target ref") from None


def metadata_from_body(body: dict, identity: ChangeRequestIdentity) -> ChangeRequestMetadata:
    try:
        base, head = body["base"], body["head"]
        repository = parse_repository(base["repo"]["html_url"])
        if (
            repository is None
            or repository.locator != identity.repository.locator
            or type(body["number"]) is not int
            or body["number"] != int(identity.locator)
        ):
            raise ValueError
        source_sha = require_commit_id(head["sha"])
        target_sha = require_commit_id(base["sha"])
        if (
            not isinstance(head["ref"], str)
            or not head["ref"]
            or not isinstance(base["ref"], str)
            or not base["ref"]
        ):
            raise ValueError
        head_repo = head["repo"]
        head_identity = parse_repository(head_repo["html_url"]) if head_repo is not None else None
        if (
            body.get("state") not in {"open", "closed"}
            or not isinstance(body.get("title"), str)
            or (body.get("body") is not None and not isinstance(body["body"], str))
            or (head_repo is not None and head_identity is None)
        ):
            raise ValueError
        return ChangeRequestMetadata(
            title=body.get("title") or f"PR #{identity.locator}",
            source_branch=head["ref"],
            target_branch=base["ref"],
            source_commit_sha=source_sha,
            target_commit_sha=target_sha,
            description=body.get("body"),
            state=body["state"],
            head_repository=head_identity,
        )
    except (KeyError, TypeError, ValueError):
        raise GitHubError(
            "GitHub PR metadata missing or inconsistent with requested identity"
        ) from None
