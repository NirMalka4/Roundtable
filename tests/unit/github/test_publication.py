from __future__ import annotations

import copy
import json
from dataclasses import replace

import pytest

from roundtable.delivery import PublishOptions, UnpublishOptions
from roundtable.github.client import GitHubError
from roundtable.github.ownership import BODY_LIMIT, Ownership
from roundtable.github.publication import run_publish, run_unpublish
from roundtable.types import ReviewScope

from .conftest import PR_URL, SOURCE, TARGET, TARGET_REF_PATH


def publish(plan, subject, configuration, client, tmp_path, **options):
    return run_publish(
        plan,
        subject,
        PublishOptions(**options),
        configuration,
        session_dir=str(tmp_path),
        client=client,
        review_complete=True,
        artifacts_root=tmp_path.parent,
    )


def retract(plan, subject, client, tmp_path, **options):
    return run_unpublish(
        plan, subject, UnpublishOptions(**options), session_dir=str(tmp_path), client=client
    )


def test_publish_uses_correct_endpoint_families_ranges_sha_and_severity(
    plan, subject, configuration, client, tmp_path
):
    report = publish(plan, subject, configuration, client, tmp_path, min_severity="medium")
    assert (
        report.ok
        and report.total == 4
        and report.eligible == 3
        and report.skipped_by_threshold == 1
    )
    assert [r.status for r in report.results] == ["posted"] * 4
    single, multi = client.comments["review"]
    assert {k: single[k] for k in ("commit_id", "path", "line", "side")} == {
        "commit_id": SOURCE,
        "path": "src/calculator.py",
        "line": 4,
        "side": "RIGHT",
    }
    assert "start_line" not in single and "position" not in single
    assert {
        k: multi[k] for k in ("commit_id", "path", "line", "side", "start_line", "start_side")
    } == {
        "commit_id": SOURCE,
        "path": "src/calculator.py",
        "line": 10,
        "side": "RIGHT",
        "start_line": 9,
        "start_side": "RIGHT",
    }
    assert len(client.comments["issue"]) == 2
    summary, fallback = client.comments["issue"]
    assert "**Timeline fallback**" in fallback["body"]
    assert (
        "src/calculator.py:1000" in fallback["body"]
        and "outside the RIGHT diff" in fallback["body"]
    )
    assert "low" in summary["body"] and "Full captured PR snapshot" in summary["body"]
    assert SOURCE in summary["body"] and TARGET in summary["body"]
    assert all(call[1].endswith("/comments") for call in client.calls if call[0] == "POST")
    assert json.loads((tmp_path / "github-publish-results.json").read_text())["ok"] is True


def test_same_saved_run_is_deduplicated_but_another_run_is_independent(
    plan, subject, configuration, client, tmp_path
):
    first = publish(plan, subject, configuration, client, tmp_path)
    ids = [r.comment_id for r in first.results]
    second = publish(plan, subject, configuration, client, tmp_path)
    assert [r.status for r in second.results] == ["skipped"] * 5
    assert [r.comment_id for r in second.results] == ids
    other = tmp_path / "other-run"
    other.mkdir()
    third = publish(plan, subject, configuration, client, other)
    assert all(r.status == "posted" for r in third.results)
    assert set(ids).isdisjoint(r.comment_id for r in third.results)


def test_dry_run_shows_owned_payloads_fallback_and_threshold_without_writes(
    plan, subject, configuration, client, tmp_path
):
    report = publish(
        plan, subject, configuration, client, tmp_path, dry_run=True, min_severity="medium"
    )
    preview = json.loads((tmp_path / "threads.json").read_text())
    assert report.ok and report.dry_run_path == str(tmp_path / "threads.json")
    assert [call for call in client.calls if call[0] in {"POST", "DELETE"}] == []
    assert preview["ownership"]["provider"] == "github"
    assert preview["ownership"]["repository"] == "contoso/examplerepo"
    assert preview["skippedByThreshold"] == 1
    assert [(c["identity"], c["family"]) for c in preview["comments"]] == [
        ("__summary__", "issue"),
        ("single", "review"),
        ("multi", "review"),
        ("fallback", "issue"),
    ]
    assert (
        preview["comments"][3]["fallback_reason"]
        == "source range is outside the RIGHT diff or crosses patch hunks"
    )


@pytest.mark.parametrize("coordinate", ["head", "base"])
def test_stale_either_coordinate_refuses_all_writes(
    plan, subject, configuration, client, tmp_path, coordinate
):
    if coordinate == "head":
        client.metadata["head"]["sha"] = "d" * 40
    else:
        client.refs[TARGET_REF_PATH]["object"]["sha"] = "d" * 40
    with pytest.raises(ValueError, match="Stale"):
        publish(plan, subject, configuration, client, tmp_path)
    assert not [c for c in client.calls if c[0] == "POST"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_cached_PR_base_cannot_hide_live_target_movement(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
    dry_run,
):
    client.refs[TARGET_REF_PATH]["object"]["sha"] = "d" * 40
    with pytest.raises(ValueError, match="Stale"):
        publish(plan, subject, configuration, client, tmp_path, dry_run=dry_run)
    assert client.metadata["base"]["sha"] == TARGET
    assert client.comments == {"review": [], "issue": []}
    assert not (tmp_path / "threads.json").exists()


@pytest.mark.parametrize("dry_run", [False, True])
def test_live_target_rechecked_after_patch_reads_even_for_dry_run(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
    monkeypatch,
    dry_run,
):
    original = client.paginate

    def paginate(path):
        result = original(path)
        if "/files?" in path:
            client.refs[TARGET_REF_PATH]["object"]["sha"] = "d" * 40
        return result

    monkeypatch.setattr(client, "paginate", paginate)
    with pytest.raises(ValueError, match="Stale"):
        publish(plan, subject, configuration, client, tmp_path, dry_run=dry_run)
    assert client.comments == {"review": [], "issue": []}
    assert not (tmp_path / "threads.json").exists()


def test_publication_still_accepts_matching_current_PR_base_and_live_target(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
):
    new_target = "d" * 40
    client.refs[TARGET_REF_PATH]["object"]["sha"] = new_target
    client.metadata["base"]["sha"] = new_target
    with pytest.raises(ValueError, match="requires a new review"):
        publish(plan, subject, configuration, client, tmp_path)
    subject.update(
        baseSha=new_target,
        targetSha=new_target,
        reviewScope=ReviewScope("full", new_target, "three-dot", TARGET).to_dict(),
    )
    report = publish(plan, subject, configuration, client, tmp_path, dry_run=True)
    preview = json.loads((tmp_path / "threads.json").read_text(encoding="utf-8"))
    assert report.ok
    assert preview["ownership"]["targetSha"] == new_target
    assert preview["ownership"]["sourceSha"] == SOURCE
    inline = [c for c in preview["comments"] if c["family"] == "review"]
    assert {(c["payload"]["line"], c["payload"].get("start_line")) for c in inline} == {
        (4, None),
        (5, None),
        (10, 9),
    }
    assert all(c["payload"]["commit_id"] == SOURCE for c in inline)
    assert client.comments == {"review": [], "issue": []}


@pytest.mark.parametrize("read_failure", [False, True])
def test_live_target_movement_or_read_failure_after_writes_is_explicit_partial(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
    read_failure,
):
    def drift(fake):
        if read_failure:
            fake.ref_error = GitHubError("Cannot read target ref", status=403)
        else:
            fake.refs[TARGET_REF_PATH]["object"]["sha"] = "d" * 40

    client.after_post = drift
    report = publish(plan, subject, configuration, client, tmp_path)
    assert not report.ok and "Partial/stale publication after writes" in report.partial_error
    assert (
        "Cannot verify live GitHub target ref" if read_failure else "saved head/live target"
    ) in report.partial_error
    assert len(report.results) == 5 and all(r.status == "posted" for r in report.results)
    saved = json.loads((tmp_path / "github-publish-results.json").read_text(encoding="utf-8"))
    assert saved["ok"] is False and saved["partial_error"] == report.partial_error


def test_historical_retraction_needs_no_live_ref_even_with_deleted_fork_head(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
):
    client.metadata["head"]["repo"]["html_url"] = "https://github.com/fork-owner/ExampleRepo"
    published = publish(plan, subject, configuration, client, tmp_path)
    client.metadata["head"]["repo"] = None
    client.metadata["state"] = "closed"
    client.refs[TARGET_REF_PATH]["object"]["sha"] = "d" * 40
    client.ref_error = GitHubError("ref deleted or inaccessible", status=404)
    client.calls.clear()
    retracted = retract(plan, subject, client, tmp_path)
    assert retracted.ok
    assert {r.comment_id for r in retracted.results} == {r.comment_id for r in published.results}
    assert client.comments == {"review": [], "issue": []}
    assert not any("/git/ref/" in call[1] for call in client.calls)


def test_drift_between_preflight_reads_refuses_before_first_write(
    plan, subject, configuration, client, tmp_path, monkeypatch
):
    original = client.paginate

    def paginate(path):
        value = original(path)
        if "/files?" in path:
            client.refs[TARGET_REF_PATH]["object"]["sha"] = "d" * 40
        return value

    monkeypatch.setattr(client, "paginate", paginate)
    with pytest.raises(ValueError, match="Stale"):
        publish(plan, subject, configuration, client, tmp_path)
    assert not [c for c in client.calls if c[0] == "POST"]


def test_mid_write_snapshot_drift_is_explicit_partial_failure(
    plan, subject, configuration, client, tmp_path
):
    client.after_post = lambda fake: fake.metadata["head"].update(sha="d" * 40)
    report = publish(plan, subject, configuration, client, tmp_path)
    assert not report.ok
    assert "Partial/stale publication after writes" in report.partial_error
    assert any(r.status == "posted" for r in report.results)


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ("https://github.com/contoso/OtherRepo/pull/7", "same GitHub"),
        ("https://github.com/contoso/ExampleRepo/pull/8", "same GitHub"),
        ("7", "same GitHub"),
        ("https://dev.azure.com/org/proj/_git/repo/pullrequest/7", "same GitHub"),
    ],
)
def test_override_must_be_exact_saved_target_before_remote_reads(
    plan, subject, configuration, client, tmp_path, override, message
):
    with pytest.raises(ValueError, match=message):
        publish(plan, subject, configuration, client, tmp_path, pr_override=override)
    assert client.calls == []


def test_same_override_is_supported(plan, subject, configuration, client, tmp_path):
    assert publish(plan, subject, configuration, client, tmp_path, pr_override=PR_URL).ok


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: s.update(mode="branch"),
        lambda s: s.pop("provider"),
        lambda s: s.update(providerRepository={}),
        lambda s: s.update(prId=8),
        lambda s: s.update(remoteUrl="https://github.com/other/repo.git"),
        lambda s: s.pop("reviewScope"),
        lambda s: s.update(baseSha="d" * 40),
    ],
)
def test_invalid_saved_provenance_is_never_published(
    plan, subject, configuration, client, tmp_path, mutate
):
    mutate(subject)
    with pytest.raises(ValueError):
        publish(plan, subject, configuration, client, tmp_path)
    assert not [call for call in client.calls if call[0] == "POST"]


def test_topology_abort_has_no_remote_effects(plan, subject, configuration, client, tmp_path):
    plan = replace(plan, abort_reason="count parity mismatch")
    with pytest.raises(ValueError, match="count parity"):
        publish(plan, subject, configuration, client, tmp_path)
    assert client.calls == []


def test_missing_patch_never_loses_findings_or_probes_with_422(
    plan, subject, configuration, client, tmp_path
):
    client.files[0].pop("patch")
    report = publish(plan, subject, configuration, client, tmp_path)
    assert report.ok and len(client.comments["issue"]) == 5 and not client.comments["review"]
    assert all("patch unavailable" in comment["body"] for comment in client.comments["issue"][1:])


@pytest.mark.parametrize("code", [401, 403, 404, 422, 429, 500, 503])
def test_post_failures_never_trigger_endpoint_downgrade_or_blind_retry(
    plan, subject, configuration, client, tmp_path, code
):
    client.post_error = GitHubError(f"GitHub API HTTP {code}", status=code, ambiguous=code >= 500)
    report = publish(plan, subject, configuration, client, tmp_path)
    assert not report.ok
    assert report.results[0].status == ("ambiguous" if code >= 500 else "failed")
    assert all(r.status == "not-attempted" for r in report.results[1:])
    assert len([call for call in client.calls if call[0] == "POST"]) == 1
    assert not client.comments["issue"]


def test_accepted_but_timed_out_write_is_reconciled_without_retry(
    plan, subject, configuration, client, tmp_path
):
    def timeout_once(fake):
        fake.after_post = None
        raise GitHubError("transport failed", ambiguous=True)

    client.after_post = timeout_once
    report = publish(plan, subject, configuration, client, tmp_path)
    assert report.ok and report.results[0].status == "reconciled"
    assert len([call for call in client.calls if call[0] == "POST"]) == 5
    assert sum(len(c) for c in client.comments.values()) == 5


def test_partial_publication_is_resumable_without_duplicating_successful_comments(
    plan, subject, configuration, client, tmp_path
):
    def fail_after_first(fake):
        fake.after_post = None
        fake.post_error = GitHubError("forbidden", status=403)

    client.after_post = fail_after_first
    first = publish(plan, subject, configuration, client, tmp_path)
    assert (
        not first.ok and first.results[0].status == "posted" and first.results[1].status == "failed"
    )
    client.post_error = None
    second = publish(plan, subject, configuration, client, tmp_path)
    assert second.ok and second.results[0].status == "skipped"
    assert sum(len(c) for c in client.comments.values()) == 5


def test_inaccessible_inventory_blocks_publish_and_unpublish_not_idempotent_absence(
    plan, subject, configuration, client, tmp_path
):
    client.list_error = GitHubError("not found", status=404)
    for operation in (
        lambda: publish(plan, subject, configuration, client, tmp_path),
        lambda: retract(plan, subject, client, tmp_path),
    ):
        with pytest.raises(GitHubError, match="not found"):
            operation()
    assert not [c for c in client.calls if c[0] in {"DELETE", "POST"}]


def test_historical_retraction_preserves_replies_sentinels_and_other_runs(
    plan, subject, configuration, client, tmp_path
):
    first = publish(plan, subject, configuration, client, tmp_path)
    first_ids = {r.comment_id for r in first.results}
    other = tmp_path / "another-run"
    other.mkdir()
    second = publish(plan, subject, configuration, client, other)
    second_ids = {r.comment_id for r in second.results}
    client.comments["issue"].append({"id": 100, "body": "unmarked sentinel", "user": {"id": 42}})
    client.comments["review"].append(
        {
            "id": 101,
            "body": "independent reply",
            "user": {"id": 42},
            "in_reply_to_id": client.comments["review"][0]["id"],
        }
    )
    client.metadata["head"]["sha"] = "d" * 40
    client.metadata["base"]["sha"] = "e" * 40
    client.metadata["state"] = "closed"
    preview = retract(plan, subject, client, tmp_path, dry_run=True)
    assert {r.comment_id for r in preview.results} == first_ids
    assert all(r.status == "planned" for r in preview.results)
    report = retract(plan, subject, client, tmp_path)
    assert report.ok and {r.comment_id for r in report.results} == first_ids
    remaining = {c["id"] for collection in client.comments.values() for c in collection}
    assert remaining == second_ids | {100, 101}
    assert first_ids.isdisjoint(remaining)
    repeated = retract(plan, subject, client, tmp_path)
    assert repeated.ok and repeated.total == 0 and repeated.results == []
    assert any("/pulls/comments/" in c[1] for c in client.calls if c[0] == "DELETE")
    assert any("/issues/comments/" in c[1] for c in client.calls if c[0] == "DELETE")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c.update(body=c["body"] + "\nedited"),
        lambda c: c.update(user={"id": 999}),
        lambda c: c.update(user=None),
        lambda c: c.update(user="unverified"),
        lambda c: c.update(body=c["body"].replace('"runId":', '"forged":')),
        lambda c: c.update(body=c["body"] + c["body"]),
        lambda c: c.update(in_reply_to_id=999),
    ],
)
def test_edited_forged_malformed_other_author_and_reply_comments_are_preserved(
    plan, subject, configuration, client, tmp_path, mutate
):
    publish(plan, subject, configuration, client, tmp_path)
    protected = client.comments["review"][0]
    mutate(protected)
    protected_id = protected["id"]
    retract(plan, subject, client, tmp_path)
    assert [c["id"] for c in client.comments["review"]] == [protected_id]
    assert not any(c[1].endswith(f"/{protected_id}") for c in client.calls if c[0] == "DELETE")


@pytest.mark.parametrize("family", ["review", "issue"])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    ("identity_kind", "semantic_hash"),
    [
        ("unknown", None),
        ("unknown", "expected"),
        ("known", None),
        ("known", 42),
        ("known", False),
        ("known", []),
        ("known", {}),
        ("known", "wrong"),
        ("known", "expected"),
    ],
)
def test_retraction_requires_known_identity_and_string_hash_without_losing_valid_comments(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
    family,
    dry_run,
    identity_kind,
    semantic_hash,
):
    published = publish(plan, subject, configuration, client, tmp_path)
    protected = client.comments[family][0]
    header, visible = protected["body"].split(" -->\n\n", 1)
    facts = json.loads(header.removeprefix("<!-- Roundtable-GitHub:v1:"))
    facts["identity"] = facts["identity"] if identity_kind == "known" else "unknown-finding"
    facts["semanticHash"] = facts["semanticHash"] if semantic_hash == "expected" else semantic_hash
    protected["body"] = (
        "<!-- Roundtable-GitHub:v1:"
        + json.dumps(facts, sort_keys=True, separators=(",", ":"))
        + " -->\n\n"
        + visible
    )
    before = copy.deepcopy(client.comments)
    intact = identity_kind == "known" and semantic_hash == "expected"
    expected = {
        (r.family, r.comment_id)
        for r in published.results
        if intact or r.comment_id != protected["id"]
    }
    client.calls.clear()
    report = retract(plan, subject, client, tmp_path, dry_run=dry_run)
    assert report.ok
    assert {(r.family, r.comment_id) for r in report.results} == expected
    assert {r.status for r in report.results} == {"planned" if dry_run else "removed"}
    if dry_run:
        assert client.comments == before
        assert not any(c[0] in {"POST", "DELETE"} for c in client.calls)
    else:
        assert client.comments == {
            name: [before[family][0]] if name == family and not intact else []
            for name in ("review", "issue")
        }
        assert protected["body"] == before[family][0]["body"]
        root = "/repos/contoso/examplerepo"
        assert {c[1] for c in client.calls if c[0] == "DELETE"} == {
            f"{root}/{'pulls' if kind == 'review' else 'issues'}/comments/{comment_id}"
            for kind, comment_id in expected
        }


@pytest.mark.parametrize(
    ("status", "expected"), [(404, "absent"), (403, "failed"), (500, "failed"), (None, "failed")]
)
def test_only_verified_delete_404_is_idempotent_success(
    plan, subject, configuration, client, tmp_path, status, expected
):
    publish(plan, subject, configuration, client, tmp_path)
    client.delete_error = GitHubError("delete failed", status=status)
    report = retract(plan, subject, client, tmp_path)
    assert all(r.status == expected for r in report.results)
    assert report.ok == (status == 404)


def test_long_unicode_body_includes_intact_owned_marker_and_coverage(
    plan, subject, configuration, client, tmp_path
):
    plan.all_findings[0].description = "🧪" * 100_000
    publish(plan, subject, configuration, client, tmp_path)
    owner = Ownership.from_subject(subject, tmp_path.name, 42)
    comment = client.comments["review"][0]
    assert len(comment["body"].encode("utf-8")) <= BODY_LIMIT
    assert "Full captured PR snapshot" in comment["body"]
    assert "truncated to fit the GitHub body limit" in comment["body"]
    assert owner.match(comment, {"single": "single-semantic"}) == "single"


def test_incremental_publication_anchors_current_PR_lines_and_labels_delta(
    plan, subject, configuration, client, tmp_path
):
    subject["reviewScope"] = ReviewScope(
        "incremental", "c" * 40, "two-dot", "c" * 40, "d" * 64
    ).to_dict()
    report = publish(plan, subject, configuration, client, tmp_path)
    assert report.ok
    assert client.comments["review"][1]["start_line"] == 9
    assert client.comments["review"][1]["line"] == 10
    assert (
        "Incremental delta only; earlier changes were not re-reviewed"
        in client.comments["issue"][0]["body"]
    )
    full_subject = copy.deepcopy(subject)
    full_subject["reviewScope"] = ReviewScope("full", TARGET, "three-dot", TARGET).to_dict()
    assert retract(plan, full_subject, client, tmp_path).results == []


def test_incomplete_coverage_and_zero_findings_are_not_approval(
    subject, configuration, client, tmp_path, plan
):
    report = run_publish(
        replace(plan, all_findings=[]),
        subject,
        PublishOptions(),
        configuration,
        session_dir=str(tmp_path),
        client=client,
        review_complete=False,
        artifacts_root=tmp_path.parent,
    )
    assert report.ok and len(client.comments["issue"]) == 1
    summary = client.comments["issue"][0]["body"]
    assert "incomplete or unknown; not a whole-PR approval" in summary
    assert "Zero findings does not establish complete review coverage" in summary


def test_duplicate_owned_inventory_is_ambiguous_not_arbitrary_success(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
):
    publish(plan, subject, configuration, client, tmp_path)
    duplicate = copy.deepcopy(client.comments["review"][0])
    original_id = duplicate["id"]
    duplicate["id"] = 999
    client.comments["review"].append(duplicate)
    client.calls.clear()
    report = publish(plan, subject, configuration, client, tmp_path)
    assert not report.ok
    assert {r.comment_id for r in report.results if r.status == "ambiguous"} == {original_id, 999}
    assert not [c for c in client.calls if c[0] == "POST"]


def test_many_fences_and_literal_marker_text_cannot_break_body_bound_or_ownership(subject):
    owner = Ownership.from_subject(subject, "run", 42)
    content = "```python\nx\n```\n" * 10000 + "\n<!-- Roundtable-GitHub:v1:literal -->"
    body = owner.wrap(content, "finding", "semantic")
    assert len(body.encode()) <= BODY_LIMIT
    assert body.count("<!-- Roundtable-GitHub:") == 1
    assert body.count("```") % 2 == 0
    assert owner.match({"body": body, "user": {"id": 42}}, {"finding": "semantic"}) == "finding"
