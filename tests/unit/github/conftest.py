from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from roundtable.bundle import resolve_bundle
from roundtable.delivery import PublishableFinding, PublishableResult
from roundtable.github import GitHubClient, GitHubError, parse_change_request
from roundtable.graph import get_configuration
from roundtable.types import ReviewScope

PR_URL = "https://github.com/contoso/ExampleRepo/pull/7"
SOURCE = "a" * 40
TARGET = "b" * 40
TARGET_REF_PATH = "/repos/contoso/examplerepo/git/ref/heads/main"
PATCH = (
    "@@ -2,4 +2,4 @@\n two\n three\n-old four\n+four\n five\n"
    "@@ -8,4 +8,4 @@\n eight\n-old nine\n-old ten\n+nine\n+ten\n eleven"
)


def pr_body(*, fork: bool = False) -> dict:
    return {
        "number": 7,
        "title": "Synthetic change",
        "body": "Mock PR context",
        "state": "open",
        "changed_files": 1,
        "merge_commit_sha": "c" * 40,
        "base": {
            "sha": TARGET,
            "ref": "main",
            "repo": {"html_url": "https://github.com/contoso/ExampleRepo"},
        },
        "head": {
            "sha": SOURCE,
            "ref": "feature",
            "repo": {
                "html_url": "https://github.com/fork-owner/ExampleRepo"
                if fork
                else "https://github.com/contoso/ExampleRepo"
            },
        },
    }


def finding(identity="single", start=4, end=None, **changes):
    value = PublishableFinding(
        identity,
        "Synthetic finding " + identity,
        "Mock evidence only.",
        "high",
        "src/calculator.py",
        start,
        end,
        0,
        1,
        (),
        identity + "-semantic",
        "blocking",
        None,
        ("CodeReview",),
    )
    return replace(value, **changes)


@pytest.fixture
def plan():
    return PublishableResult(
        [
            finding(),
            finding("multi", 9, 10),
            finding("low", 5, severity="low"),
            finding("fallback", 1000),
        ],
        "synthetic-run",
        "REJECT",
    )


@pytest.fixture
def configuration():
    return get_configuration(resolve_bundle("inspectorx"))


@pytest.fixture
def subject():
    pr = parse_change_request(PR_URL)
    return {
        "mode": "pr",
        "provider": "github",
        "prUrl": PR_URL,
        "prId": 7,
        "providerRepository": pr.repository.to_dict(),
        "remoteUrl": pr.repository.canonical_url,
        "sourceSha": SOURCE,
        "baseSha": TARGET,
        "targetSha": TARGET,
        "sourceBranch": "feature",
        "targetBranch": "main",
        "reviewScope": ReviewScope("full", TARGET, "three-dot", TARGET).to_dict(),
    }


class FakeClient(GitHubClient):
    """Stateful fake models only GitHub requests; never opens a transport."""

    def __init__(self):
        self.metadata = pr_body()
        # PR base.sha is a cached diff snapshot, independent of the live ref tip.
        self.refs = {
            TARGET_REF_PATH: {
                "ref": "refs/heads/main",
                "object": {"type": "commit", "sha": TARGET},
            },
        }
        self.ref_error = None
        self.files = [
            {
                "filename": "src/calculator.py",
                "status": "modified",
                "patch": PATCH,
                "additions": 3,
                "deletions": 3,
            }
        ]
        self.comments = {"review": [], "issue": []}
        self.calls = []
        self.next_id = 1
        self.after_post = None
        self.post_error = None
        self.list_error = None
        self.delete_error = None
        self.comparison = None
        self.compare_error = None

    def get(self, path):
        self.calls.append(("GET", path))
        if path == "/user":
            return {"id": 42, "login": "test-author"}
        if "/compare/" in path:
            if self.compare_error:
                raise self.compare_error
            return copy.deepcopy(self.comparison)
        if "/git/ref/" in path:
            if self.ref_error:
                raise self.ref_error
            if path not in self.refs:
                raise GitHubError("GitHub API HTTP 404", status=404)
            return copy.deepcopy(self.refs[path])
        return copy.deepcopy(self.metadata)

    def paginate(self, path):
        self.calls.append(("LIST", path))
        if self.list_error:
            raise self.list_error
        if "/files?" in path:
            return copy.deepcopy(self.files)
        return copy.deepcopy(self.comments["review" if "/pulls/" in path else "issue"])

    def post(self, path, payload):
        self.calls.append(("POST", path, copy.deepcopy(payload)))
        if self.post_error:
            raise self.post_error
        family = "review" if "/pulls/" in path else "issue"
        item = {**copy.deepcopy(payload), "id": self.next_id, "user": {"id": 42}}
        self.next_id += 1
        self.comments[family].append(item)
        if self.after_post:
            self.after_post(self)
        return copy.deepcopy(item)

    def delete(self, path):
        self.calls.append(("DELETE", path))
        if self.delete_error:
            raise self.delete_error
        family = "review" if "/pulls/" in path else "issue"
        identity = int(path.rsplit("/", 1)[1])
        self.comments[family] = [item for item in self.comments[family] if item["id"] != identity]


@pytest.fixture
def client():
    return FakeClient()
