from __future__ import annotations

import copy

import pytest

from roundtable.github import GitHubError, GitHubProvider, parse_change_request
from roundtable.types import ReviewScope

from .conftest import PR_URL, SOURCE, TARGET, TARGET_REF_PATH, finding
from .test_publication import publish, retract

ADVANCED = "d" * 40
COMPARE = f"/repos/contoso/examplerepo/compare/{ADVANCED}...{SOURCE}"


@pytest.fixture
def advanced(client, subject):
    client.refs[TARGET_REF_PATH]["object"]["sha"] = ADVANCED
    client.comparison = {
        "base_commit": {"sha": ADVANCED},
        "merge_base_commit": {"sha": TARGET},
        "commits": [{"sha": SOURCE}],
        "files": copy.deepcopy(client.files),
    }
    subject.update(
        targetSha=ADVANCED,
        baseSha=ADVANCED,
        reviewScope=ReviewScope("full", ADVANCED, "three-dot", TARGET).to_dict(),
    )
    return subject


@pytest.mark.parametrize("fork", [False, True])
@pytest.mark.parametrize("scope", ["full", "incremental"])
def test_new_capture_and_publication_use_live_target_despite_historical_PR_base(
    advanced,
    client,
    configuration,
    plan,
    tmp_path,
    fork,
    scope,
):
    if fork:
        client.metadata["head"]["repo"]["html_url"] = "https://github.com/fork-owner/ExampleRepo"
    captured = GitHubProvider(client).fetch_metadata(parse_change_request(PR_URL))
    assert captured.target_commit_sha == ADVANCED and captured.source_commit_sha == SOURCE
    assert client.metadata["base"]["sha"] == TARGET
    if scope == "incremental":
        advanced["reviewScope"] = ReviewScope(
            "incremental",
            "c" * 40,
            "two-dot",
            "c" * 40,
            "e" * 64,
        ).to_dict()
    report = publish(plan, advanced, configuration, client, tmp_path, min_severity="medium")
    assert report.ok
    assert [r.identity for r in report.results] == ["__summary__", "single", "multi", "fallback"]
    assert [c["line"] for c in client.comments["review"]] == [4, 10]
    assert all(c["commit_id"] == SOURCE for c in client.comments["review"])
    summary = client.comments["issue"][0]["body"]
    assert f"Target: [`{ADVANCED[:12]}`]" in summary
    assert ("Full captured PR snapshot" if scope == "full" else "Incremental delta only") in summary
    assert ("GET", COMPARE) in client.calls
    client.calls.clear()
    client.compare_error = GitHubError("historical comparison unavailable", status=404)
    client.ref_error = GitHubError("historical ref unavailable", status=404)
    client.metadata["head"]["repo"] = None
    client.metadata["state"] = "closed"
    removed = retract(plan, advanced, client, tmp_path)
    assert removed.ok and {r.comment_id for r in removed.results} == {
        r.comment_id for r in report.results
    }
    assert client.comments == {"review": [], "issue": []}
    assert not any("/compare/" in c[1] or "/git/ref/" in c[1] for c in client.calls)


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("wrong-target", "identity"),
        ("wrong-source", "identity"),
        ("wrong-merge-base", "identity"),
        ("missing-files", "unavailable"),
        ("invalid-files", "unavailable"),
        ("file-limit", "300-file"),
        ("different-patch", "match"),
        ("different-status", "match"),
        ("different-blob", "match"),
        ("different-rename", "match"),
        ("missing-file", "match"),
        ("missing-patch", "patch"),
        ("truncated-patch", "patch"),
        ("duplicate-file", "incomplete"),
    ],
)
def test_unproven_comparison_never_invents_anchors_or_loses_findings(
    advanced,
    client,
    configuration,
    plan,
    tmp_path,
    mutation,
    reason,
):
    comparison = client.comparison
    if mutation == "wrong-target":
        comparison["base_commit"]["sha"] = TARGET
    elif mutation == "wrong-source":
        comparison["commits"][-1]["sha"] = TARGET
    elif mutation == "wrong-merge-base":
        comparison["merge_base_commit"]["sha"] = ADVANCED
    elif mutation == "missing-files":
        comparison.pop("files")
    elif mutation == "invalid-files":
        comparison["files"] = [None]
    elif mutation == "file-limit":
        comparison["files"] += [
            {**client.files[0], "filename": f"src/file-{i}.py"} for i in range(299)
        ]
    elif mutation == "different-patch":
        comparison["files"][0]["patch"] = client.files[0]["patch"].replace("+four", "+other")
    elif mutation == "different-status":
        comparison["files"][0]["status"] = "renamed"
    elif mutation == "different-blob":
        comparison["files"][0]["sha"] = "f" * 40
    elif mutation == "different-rename":
        comparison["files"][0]["previous_filename"] = "old.py"
    elif mutation == "missing-file":
        comparison["files"] = []
    elif mutation == "missing-patch":
        comparison["files"][0].pop("patch")
    elif mutation == "truncated-patch":
        comparison["files"][0]["patch"] = "@@ -1,3 +1,3 @@\n one"
    else:
        comparison["files"].append(copy.deepcopy(comparison["files"][0]))
    report = publish(plan, advanced, configuration, client, tmp_path)
    assert report.ok
    assert [r.identity for r in report.results] == [
        "__summary__",
        "single",
        "multi",
        "fallback",
        "low",
    ]
    assert client.comments["review"] == [] and len(client.comments["issue"]) == 5
    assert all("Timeline fallback" in c["body"] for c in client.comments["issue"][1:])
    assert reason in client.comments["issue"][1]["body"]


def test_coherence_is_per_file_not_an_all_or_nothing_shape_match(
    advanced,
    client,
    configuration,
    plan,
    tmp_path,
):
    other = {**client.files[0], "filename": "src/other.py"}
    client.files.append(other)
    client.metadata["changed_files"] = 2
    client.comparison["files"].append({**other, "patch": other["patch"].replace("+four", "+other")})
    plan.all_findings.append(finding("other", file_path="src/other.py"))
    report = publish(plan, advanced, configuration, client, tmp_path, min_severity="medium")
    assert report.ok
    assert {c["path"] for c in client.comments["review"]} == {"src/calculator.py"}
    assert len(client.comments["review"]) == 2
    other_result = next(r for r in report.results if r.identity == "other")
    assert other_result.family == "issue" and other_result.status == "posted"
    assert "does not match" in next(
        c["body"] for c in client.comments["issue"] if c["id"] == other_result.comment_id
    )


def test_complete_comparison_below_file_cap_keeps_anchors_even_with_capped_commit_history(
    advanced,
    client,
    configuration,
    plan,
    tmp_path,
):
    client.comparison["files"] += [
        {**client.files[0], "filename": f"src/file-{i}.py"} for i in range(298)
    ]
    client.comparison["total_commits"] = 1000
    client.comparison["commits"] = [{"sha": "e" * 40}] * 249 + [{"sha": SOURCE}]
    report = publish(plan, advanced, configuration, client, tmp_path, min_severity="medium")
    assert report.ok
    assert [c["line"] for c in client.comments["review"]] == [4, 10]
    assert [c for c in client.calls if "/compare/" in c[1]] == [("GET", COMPARE)]


@pytest.mark.parametrize("during_write", [False, True])
def test_advanced_target_drift_still_refuses_or_reports_partial(
    advanced,
    client,
    configuration,
    plan,
    tmp_path,
    monkeypatch,
    during_write,
):
    if during_write:
        client.after_post = lambda current: current.refs[TARGET_REF_PATH]["object"].update(
            sha="e" * 40,
        )
        report = publish(plan, advanced, configuration, client, tmp_path)
        assert not report.ok and "Partial/stale" in report.partial_error
    else:
        original = client.get

        def get(path):
            body = original(path)
            if "/compare/" in path:
                client.refs[TARGET_REF_PATH]["object"]["sha"] = "e" * 40
            return body

        monkeypatch.setattr(client, "get", get)
        with pytest.raises(ValueError, match="Stale"):
            publish(plan, advanced, configuration, client, tmp_path, dry_run=True)
        assert client.comments == {"review": [], "issue": []}
        assert not (tmp_path / "threads.json").exists()


def test_unavailable_compare_fails_explicitly_without_writes(
    advanced,
    client,
    configuration,
    plan,
    tmp_path,
):
    client.compare_error = GitHubError("synthetic comparison failure", status=403)
    with pytest.raises(GitHubError, match="synthetic comparison failure"):
        publish(plan, advanced, configuration, client, tmp_path)
    assert client.comments == {"review": [], "issue": []}
