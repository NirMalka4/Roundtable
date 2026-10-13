"""Offline snapshot/run publication contracts shared by both bundle renderers."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

import pytest

from roundtable.ado import pr_threads, publish_flow
from roundtable.ado.anchor import resolve_reviewed_iteration
from roundtable.ado.comment_format import DefaultCommenter, with_summary_scope
from roundtable.ado.pr_iterations import IterationRef
from roundtable.ado.pr_threads import PreparedComment, PrThreadPoster, TransportError
from roundtable.ado.publication_ownership import PublicationOwnership, publication_envelope
from roundtable.ado.publish_flow import PublishOptions, resolve_publish_pr, run_publish
from roundtable.ado.sink import AzureDevOpsPublisher
from roundtable.ado.unpublish_flow import UnpublishOptions, run_unpublish
from roundtable.bundle import resolve_bundle
from roundtable.delivery import PublishableResult
from roundtable.graph import get_configuration
from roundtable.inputs import PrMetadata, PrReference
from roundtable.types import ReviewScope, opaque_run_id
from tests.unit.ado.test_publish_flow import _finding

TARGET, SOURCE, PREVIOUS = "b" * 40, "a" * 40, "c" * 40
PR = PrReference(org="o", project="p", repo_name="r", pr_id=42)
FULL = ReviewScope("full", TARGET, "three-dot", "d" * 40)
DELTA = ReviewScope("incremental", PREVIOUS, "two-dot", PREVIOUS, opaque_run_id("parent"))


def _visible_content(content):
    return re.sub(r"<!-- [^\n]* -->\s*", "", content).strip()


def _commit_links(content):
    return [
        (label, urlsplit(url)) for label, url in re.findall(r"\[`([^`]+)`\]\(([^)]+)\)", content)
    ]


def subject(scope=FULL):
    return {
        "mode": "pr",
        "prId": 42,
        "remoteUrl": "https://dev.azure.com/o/p/_git/r",
        "baseSha": TARGET,
        "targetSha": TARGET,
        "sourceSha": SOURCE,
        "reviewScope": scope.to_dict(),
        "prChangedFiles": ["svc/x.cs"],
    }


def branch_subject(scope=FULL):
    return {
        "mode": "branch",
        "remoteUrl": "https://dev.azure.com/o/p/_git/r",
        "baseSha": FULL.effective_base_sha,
        "targetSha": TARGET,
        "sourceSha": SOURCE,
        "reviewScope": scope.to_dict(),
    }


def metadata(target=TARGET, source=SOURCE):
    return PrMetadata("PR", "feature", "main", source, target)


class MemoryADO:
    def __init__(self):
        self.threads = []
        self.writes = []
        self.ambiguous_post = False
        self.on_post = lambda: None

    def request(self, method, url, *, headers, body, timeout):
        if method == "GET":
            return 200, json.dumps({"value": self.threads})
        payload = json.loads(body) if body is not None else None
        self.writes.append((method, payload))
        if method == "POST":
            thread = {**payload, "id": len(self.threads) + 1}
            thread["comments"][0]["id"] = 1
            self.threads.append(thread)
            self.on_post()
            if self.ambiguous_post:
                raise TransportError("timeout after apply")
            return 201, json.dumps({"id": thread["id"]})
        if method == "DELETE":
            thread_id = int(url.split("/threads/")[1].split("/")[0])
            self.threads[thread_id - 1]["comments"] = []
            return 204, ""
        if method == "PATCH":
            thread_id = int(url.split("/threads/")[1].split("/")[0].split("?")[0])
            thread = self.threads[thread_id - 1]
            if "/comments/" in url:
                comment_id = int(url.split("/comments/")[1].split("?")[0])
                next(c for c in thread["comments"] if c["id"] == comment_id).update(payload)
            else:
                thread.update(payload)
            return 200, "{}"
        raise AssertionError(f"Unexpected mutation {method}")


@pytest.fixture
def ado(monkeypatch):
    monkeypatch.setattr(pr_threads, "ado_auth_header", lambda: "Basic fake")
    monkeypatch.setattr(publish_flow, "stamp_adoption_label", lambda *a, **k: ("label", "present"))
    return MemoryADO()


def publish(ado, path, *, subj=None, result=None, bundle="inspectorx", **kwargs):
    return run_publish(
        result or PublishableResult([_finding()], "renderer-session", "APPROVE"),
        subject() if subj is None else subj,
        {"changedFiles": ["svc/x.cs"]},
        kwargs.pop("options", PublishOptions()),
        get_configuration(resolve_bundle(bundle)),
        session_dir=str(path),
        artifacts_root=path.parent,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
        iteration_fetcher=kwargs.pop(
            "iteration_fetcher", lambda pr: [IterationRef(3, SOURCE, TARGET)]
        ),
        changes_fetcher=lambda pr, ordinal: {"svc/x.cs": 17},
        metadata_fetcher=kwargs.pop("metadata_fetcher", lambda pr: metadata()),
        **kwargs,
    )


@pytest.mark.parametrize(
    "edit",
    [
        lambda s: s.pop("reviewScope"),
        lambda s: s["reviewScope"].update(extra=True),
        lambda s: s.update(sourceSha="short"),
        lambda s: s.update(baseSha="e" * 40),
        lambda s: s.update(targetSha="e" * 40),
    ],
)
def test_untrusted_provenance_blocks_before_any_ado_access(ado, tmp_path, edit):
    subj = subject()
    edit(subj)
    with pytest.raises(ValueError):
        publish(
            ado,
            tmp_path,
            subj=subj,
            metadata_fetcher=lambda pr: pytest.fail("untrusted provenance must fail first"),
        )
    assert ado.threads == [] and ado.writes == []


@pytest.mark.parametrize("target,source", [("e" * 40, SOURCE), (TARGET, "f" * 40)])
def test_both_snapshot_coordinates_checked_before_mutation(ado, tmp_path, target, source):
    with pytest.raises(ValueError):
        publish(ado, tmp_path, metadata_fetcher=lambda pr: metadata(target, source))
    assert ado.threads == [] and ado.writes == []


def test_unavailable_metadata_blocks_even_dry_run(ado, tmp_path):
    def offline(pr):
        raise RuntimeError("offline")

    with pytest.raises(RuntimeError):
        publish(ado, tmp_path, metadata_fetcher=offline, options=PublishOptions(dry_run=True))
    assert ado.writes == []
    assert not (tmp_path / "threads.json").exists()


def test_pr_override_must_be_same_identity():
    with pytest.raises(ValueError):
        resolve_publish_pr(subject(), "99")
    with pytest.raises(ValueError):
        resolve_publish_pr(subject(), "https://dev.azure.com/o/p/_git/other/pullrequest/42")
    alias = resolve_publish_pr(subject(), "https://o.visualstudio.com/p/_git/r/pullrequest/42")
    assert alias.pr_id == 42
    assert PublicationOwnership.from_subject(alias, subject(), "run").publication_hash("hash") == (
        PublicationOwnership.from_subject(PR, subject(), "run").publication_hash("hash")
    )


def test_identity_decodes_url_components_once_not_twice():
    subj = subject()
    subj["remoteUrl"] = "https://dev.azure.com/o/p/_git/repo%2520name"
    same = resolve_publish_pr(subj, "https://dev.azure.com/o/p/_git/repo%2520name/pullrequest/42")
    assert same.repo_name == "repo%20name"
    with pytest.raises(ValueError):
        resolve_publish_pr(subj, "https://dev.azure.com/o/p/_git/repo%252520name/pullrequest/42")


@pytest.mark.parametrize(
    "iterations",
    [
        [IterationRef(1, SOURCE)],
        [IterationRef(1, SOURCE, "e" * 40)],
        [IterationRef(1, SOURCE, TARGET), IterationRef(2, SOURCE, TARGET)],
        [IterationRef(1, SOURCE[:12], TARGET)],
        [IterationRef(0, SOURCE, TARGET)],
        [IterationRef(True, SOURCE, TARGET)],
    ],
)
def test_only_unambiguous_exact_target_source_can_anchor(ado, tmp_path, iterations):
    report = publish(ado, tmp_path, iteration_fetcher=lambda pr: iterations)
    assert report.ok and (report.inline, report.general) == (0, 1)
    thread = ado.threads[0]
    assert "threadContext" not in thread and "pullRequestThreadContext" not in thread
    content = thread["comments"][0]["content"]
    assert (
        publication_envelope(content)
        == PublicationOwnership.from_subject(PR, subject(), tmp_path.name).to_dict()
    )
    assert report.anchor_warnings


def test_target_disambiguates_same_source_iterations():
    resolution = resolve_reviewed_iteration(
        [IterationRef(1, SOURCE, "e" * 40), IterationRef(2, SOURCE, TARGET)], SOURCE, TARGET
    )
    assert resolution.ordinal == 2 and resolution.reason is None


@pytest.mark.parametrize("bundle", ["inspectorx", "buddies"])
def test_full_snapshot_keeps_inline_coordinates_and_adapter_ownership(ado, tmp_path, bundle):
    finding = _finding()
    report = publish(
        ado,
        tmp_path / "saved-run",
        bundle=bundle,
        result=PublishableResult([finding], "renderer-session", "REJECT"),
    )
    assert report.ok and (report.inline, report.general) == (1, 0)
    assert ado.threads[0]["threadContext"] == {
        "filePath": "/svc/x.cs",
        "rightFileStart": {"line": 10, "offset": 1},
        "rightFileEnd": {"line": 12, "offset": 1},
    }
    assert ado.threads[0]["pullRequestThreadContext"] == {
        "iterationContext": {"firstComparingIteration": 3, "secondComparingIteration": 3},
        "changeTrackingId": 17,
    }
    owner = PublicationOwnership.from_subject(PR, subject(), "saved-run")
    for thread in ado.threads:
        assert publication_envelope(thread["comments"][0]["content"]) == owner.to_dict()
    assert report.results[0].status == report.summary_status == "posted"
    assert finding.stable_hash == "aaa111"
    assert pr_threads.parse_watermark_hashes(ado.threads[0]["comments"][0]["content"]) == {
        owner.publication_hash(finding.stable_hash)
    }


@pytest.mark.parametrize("cumulative", [["svc/x.cs"], ["svc/other.cs"]])
def test_incremental_membership_is_cumulative_not_delta(ado, tmp_path, cumulative):
    subj = subject(DELTA)
    subj["prChangedFiles"] = cumulative
    # The delta list intentionally says the opposite; validation data stays separate.
    report = run_publish(
        PublishableResult([_finding()], "render-id", "APPROVE"),
        subj,
        {"changedFiles": [] if "svc/x.cs" in cumulative else ["svc/x.cs"]},
        PublishOptions(),
        get_configuration(resolve_bundle("buddies")),
        session_dir=str(tmp_path),
        artifacts_root=tmp_path.parent,
        metadata_fetcher=lambda pr: metadata(),
        iteration_fetcher=lambda pr: [IterationRef(3, SOURCE, TARGET)],
        changes_fetcher=lambda *a: {},
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
    )
    expected_inline = int("svc/x.cs" in cumulative)
    assert (report.inline, report.general) == (expected_inline, 1 - expected_inline)
    for thread in ado.threads:
        text = thread["comments"][0]["content"]
        assert publication_envelope(text)["reviewScope"] == DELTA.to_dict()


def test_incremental_without_cumulative_membership_requires_new_review(ado, tmp_path):
    subj = subject(DELTA)
    del subj["prChangedFiles"]
    with pytest.raises(ValueError):
        publish(ado, tmp_path, subj=subj)
    assert ado.writes == []


@pytest.mark.parametrize("bundle", ["inspectorx", "buddies"])
def test_zero_findings_still_posts_snapshot_summary_without_claiming_coverage(
    ado, tmp_path, bundle
):
    report = publish(
        ado,
        tmp_path,
        bundle=bundle,
        subj=subject(DELTA),
        result=PublishableResult([], "render-id", "UNKNOWN"),
    )
    assert report.ok and report.total == 0 and report.results == []
    assert report.summary_status == "posted" and len(ado.threads) == 1
    text = ado.threads[0]["comments"][0]["content"]
    assert (
        publication_envelope(text)
        == PublicationOwnership.from_subject(PR, subject(DELTA), tmp_path.name).to_dict()
    )
    assert ado.threads[0]["status"] == 4


@pytest.mark.parametrize("scope", [FULL, DELTA])
@pytest.mark.parametrize("has_findings", [False, True])
def test_real_buddies_renderer_keeps_coverage_and_gets_adapter_envelope(
    ado, tmp_path, monkeypatch, scope, has_findings
):
    from tests.unit.configs.buddies.plugins.test_buddies_publish import _example, _project

    claims = [_example("judge")["claims"][0]] if has_findings else []
    result = _project(claims, session_dir=str(tmp_path))
    assert result is not None and result.commenter.name == "buddies_claims"
    summaries = []

    def compose(content, scope_line, *, notices=()):
        summaries.append((content, tuple(notices)))
        return with_summary_scope(content, scope_line, notices=notices)

    monkeypatch.setattr(publish_flow, "with_summary_scope", compose)
    report = publish(ado, tmp_path, result=result, subj=subject(scope), bundle="buddies")
    assert report.ok and report.total == int(has_findings)
    assert len(ado.threads) == 1 + int(has_findings)
    for thread in ado.threads:
        content = thread["comments"][0]["content"]
        assert publication_envelope(content)["reviewScope"] == scope.to_dict()
        assert len(pr_threads.parse_watermark_hashes(content)) == 1
    expected = result.commenter.render_summary(
        tmp_path.name, result.verdict, result.all_findings, published=result.all_findings
    )
    content, notices = summaries[0]
    assert content[: len(expected)] == expected
    assert (len(content) > len(expected)) == (not has_findings)
    assert len(notices) == 1 + int(scope.kind == "incremental")


@pytest.mark.parametrize("ambiguous", [False, True])
def test_fresh_runs_are_independent_and_same_saved_run_is_idempotent(ado, tmp_path, ambiguous):
    ado.ambiguous_post = ambiguous
    first = publish(ado, tmp_path / "session_20260101000000_private-a")
    first_threads = json.loads(json.dumps(ado.threads))
    again = publish(ado, tmp_path / "session_20260101000000_private-a")
    second = publish(ado, tmp_path / "session_20260101000000_private-b")
    assert first.ok and first.summary_status == "posted"
    assert again.ok and again.already_published
    assert second.ok and not second.already_published
    assert len(ado.threads) == 4
    assert ado.threads[:2] == first_threads  # comments AND statuses unchanged
    assert [method for method, _ in ado.writes] == ["POST"] * 4
    hashes = [pr_threads.parse_watermark_hashes(t["comments"][0]["content"]) for t in ado.threads]
    assert len(set.union(*hashes)) == 4


@pytest.mark.parametrize("movement", ["target", "source", "offline"])
def test_snapshot_change_after_writes_is_explicit_partial_not_atomic_success(
    ado, tmp_path, movement
):
    def current(pr):
        if not ado.threads:
            return metadata()
        if movement == "offline":
            raise RuntimeError("offline")
        return metadata(
            target="e" * 40 if movement == "target" else TARGET,
            source="f" * 40 if movement == "source" else SOURCE,
        )

    report = publish(ado, tmp_path, metadata_fetcher=current)
    assert not report.ok and report.failed == 1
    assert report.partial_error is not None
    assert len(ado.threads) == 2 and report.posted == 1
    assert report.label_action == "skipped"


def test_snapshot_is_rechecked_after_label_mutation(ado, tmp_path, monkeypatch):
    labelled = False

    def label(*args, **kwargs):
        nonlocal labelled
        labelled = True
        return "label", "added"

    monkeypatch.setattr(publish_flow, "stamp_adoption_label", label)
    report = publish(
        ado,
        tmp_path,
        metadata_fetcher=lambda pr: metadata(source="f" * 40) if labelled else metadata(),
    )
    assert not report.ok and report.failed == 1
    assert report.label_action == "added"
    assert report.partial_error is not None
    assert report.summary_status == "posted"


@pytest.mark.parametrize("scope", [None, FULL, DELTA])
def test_branch_publication_keeps_legacy_base_and_source_only_iteration_semantics(
    ado, tmp_path, scope
):
    source = SOURCE if scope is not None else "legacy-short-sha"
    branch = {
        "mode": "branch",
        "sourceSha": source,
        "baseSha": FULL.effective_base_sha if scope is not None else "legacy-base",
        "remoteUrl": "https://dev.azure.com/o/p/_git/r",
    }
    if scope is not None:
        branch.update(reviewScope=scope.to_dict(), targetSha=TARGET)
        assert branch["baseSha"] != branch["targetSha"]
    report = publish(
        ado,
        tmp_path,
        subj=branch,
        options=PublishOptions(pr_override="42"),
        iteration_fetcher=lambda pr: [IterationRef(3, source)],
        metadata_fetcher=lambda pr: pytest.fail("branch mode has no PR-pinned scope contract"),
    )
    assert report.ok and (report.inline, report.general) == (1, 0)
    assert ado.threads[0]["pullRequestThreadContext"]["iterationContext"] == {
        "firstComparingIteration": 3,
        "secondComparingIteration": 3,
    }
    envelope = publication_envelope(ado.threads[0]["comments"][0]["content"])
    if scope is None:
        assert envelope is None
        assert pr_threads.parse_watermark_hashes(ado.threads[0]["comments"][0]["content"]) == {
            "aaa111"
        }
    else:
        assert envelope == PublicationOwnership.from_subject(PR, branch, tmp_path.name).to_dict()
        assert envelope["reviewMode"] == "branch" and envelope["targetSha"] == TARGET
    result = PublishableResult([_finding()], "renderer-session", "APPROVE")
    retracted = run_unpublish(
        result,
        branch,
        UnpublishOptions(pr_override="42"),
        session_dir=str(tmp_path),
        artifacts_root=tmp_path.parent,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
    )
    assert retracted.ok and retracted.removed == 2


@pytest.mark.parametrize("target", [None, "e" * 40])
def test_full_branch_scope_requires_actual_selected_target_not_legacy_base(ado, tmp_path, target):
    branch = {
        "mode": "branch",
        "baseSha": TARGET,
        "sourceSha": SOURCE,
        "remoteUrl": "https://dev.azure.com/o/p/_git/r",
        "reviewScope": FULL.to_dict(),
    }
    if target is not None:
        branch["targetSha"] = target
    with pytest.raises(ValueError):
        publish(
            ado,
            tmp_path,
            subj=branch,
            options=PublishOptions(pr_override="42"),
            metadata_fetcher=lambda pr: pytest.fail("branch never reads PR snapshot metadata"),
        )
    assert ado.writes == [] and ado.threads == []


@pytest.mark.parametrize("scope", [FULL, DELTA])
@pytest.mark.parametrize("ambiguous", [False, True])
@pytest.mark.parametrize("destination", ["42", "https://dev.azure.com/o/p/_git/r/pullrequest/99"])
def test_scoped_branch_runs_own_comments_and_retract_only_the_saved_run(
    ado, tmp_path, scope, ambiguous, destination
):
    subj = branch_subject(scope)
    result = PublishableResult([_finding()], "same-renderer-session", "APPROVE")
    old_path = tmp_path / "session_20260101000000_private-a"
    new_path = tmp_path / "session_20260101000000_private-b"
    ado.ambiguous_post = ambiguous

    def publish_branch(path):
        return publish(
            ado,
            path,
            subj=subj,
            result=result,
            options=PublishOptions(pr_override=destination),
            # Branch/evaluation anchors retain source-only iteration semantics.
            iteration_fetcher=lambda pr: [IterationRef(3, SOURCE)],
            metadata_fetcher=lambda pr: pytest.fail("branch publication must not check freshness"),
        )

    first = publish_branch(old_path)
    old_threads = json.loads(json.dumps(ado.threads))
    second = publish_branch(new_path)
    assert first.ok and second.ok
    assert first.posted == second.posted == 1
    assert first.summary_status == second.summary_status == "posted"
    assert not first.already_published and not second.already_published
    assert (first.inline, second.inline) == (1, 1)
    assert len(ado.threads) == 4
    assert ado.threads[:2] == old_threads  # no refresh or status change to the earlier run
    assert [method for method, _ in ado.writes] == ["POST"] * 4

    expected_pr_id = 42 if destination == "42" else 99
    for index, path in [(0, old_path), (2, new_path)]:
        for thread in ado.threads[index : index + 2]:
            content = thread["comments"][0]["content"]
            envelope = publication_envelope(content)
            assert envelope["reviewMode"] == "branch"
            assert envelope["runId"] == opaque_run_id(path.name)
            assert envelope["targetSha"] == TARGET != subj["baseSha"]
            assert envelope["sourceSha"] == SOURCE
            assert envelope["reviewScope"] == scope.to_dict()
            assert envelope["pr"][-1] == expected_pr_id
        assert ado.threads[index]["pullRequestThreadContext"]["iterationContext"] == {
            "firstComparingIteration": 3,
            "secondComparingIteration": 3,
        }

    before_republish = json.loads(json.dumps(ado.threads))
    again = publish_branch(old_path)
    assert again.ok and again.already_published
    assert again.results[0].status == again.summary_status == "skipped"
    assert ado.threads == before_republish and len(ado.writes) == 4
    hashes = [pr_threads.parse_watermark_hashes(t["comments"][0]["content"]) for t in ado.threads]
    assert len(set.union(*hashes)) == 4
    newer_threads = json.loads(json.dumps(ado.threads[2:]))

    retracted = run_unpublish(
        result,
        subj,
        UnpublishOptions(pr_override=destination),
        session_dir=str(old_path),
        artifacts_root=tmp_path,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
        iteration_fetcher=lambda pr: pytest.fail("historical branch retraction must not fetch"),
        pr_source_ref_fetcher=lambda pr: pytest.fail("historical branch retraction must not fetch"),
    )
    assert retracted.ok and (retracted.matched, retracted.removed) == (2, 2)
    assert ado.threads[2:] == newer_threads
    assert [t["status"] for t in ado.threads[:2]] == [t["status"] for t in old_threads]
    assert [method for method, _ in ado.writes] == ["POST"] * 4 + ["DELETE"] * 2
    absent = run_unpublish(
        result,
        subj,
        UnpublishOptions(pr_override=destination),
        session_dir=str(old_path),
        artifacts_root=tmp_path,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
    )
    assert absent.ok and absent.matched == 0 and absent.results == []
    assert ado.threads[2:] == newer_threads and len(ado.writes) == 6
    assert subj["baseSha"] == FULL.effective_base_sha


@pytest.mark.parametrize("scope", [FULL, DELTA])
@pytest.mark.parametrize("bundle", ["inspectorx", "buddies"])
def test_zero_finding_scoped_branches_have_independent_owned_summaries(
    ado, tmp_path, scope, bundle
):
    result = PublishableResult([], "render-session", "UNKNOWN")
    for name in ["old-run", "new-run"]:
        report = publish(
            ado,
            tmp_path / name,
            subj=branch_subject(scope),
            result=result,
            bundle=bundle,
            options=PublishOptions(pr_override="42"),
            iteration_fetcher=lambda pr: [IterationRef(3, SOURCE)],
            metadata_fetcher=lambda pr: pytest.fail("branch never checks PR freshness"),
        )
        assert report.ok and report.results == [] and report.summary_status == "posted"
    assert len(ado.threads) == 2 and [m for m, _ in ado.writes] == ["POST", "POST"]
    hashes = []
    for thread, name in zip(ado.threads, ["old-run", "new-run"], strict=True):
        content = thread["comments"][0]["content"]
        assert publication_envelope(content)["reviewMode"] == "branch"
        assert publication_envelope(content)["runId"] == opaque_run_id(name)
        assert publication_envelope(content)["reviewScope"] == scope.to_dict()
        assert thread["status"] == 4
        hashes.append(pr_threads.parse_watermark_hashes(content))
    assert hashes[0].isdisjoint(hashes[1])


@pytest.mark.parametrize("mode", [None, "unexpected", {"kind": "branch"}, 42])
def test_scoped_publication_rejects_unsupported_saved_review_mode(ado, tmp_path, mode):
    subj = subject()
    subj["mode"] = mode
    with pytest.raises(ValueError):
        publish(
            ado,
            tmp_path,
            subj=subj,
            metadata_fetcher=lambda pr: pytest.fail("invalid mode must fail before reads"),
        )
    assert ado.threads == [] and ado.writes == []


def test_renderer_without_markers_still_receives_ownership_envelope(ado, tmp_path):
    class Renderer:
        def render_thread(self, *a, **k):
            return "custom finding"

        def render_summary(self, *a, **k):
            return "custom summary"

    report = publish(
        ado,
        tmp_path,
        subj=subject(DELTA),
        result=PublishableResult([_finding()], "render-id", "APPROVE", commenter=Renderer()),
    )
    assert report.ok
    for thread in ado.threads:
        content = thread["comments"][0]["content"]
        assert publication_envelope(content)["reviewScope"] == DELTA.to_dict()
        assert len(pr_threads.parse_watermark_hashes(content)) == 1


def test_adapter_envelope_respects_existing_size_bound_and_preserves_artifact_footer(ado, tmp_path):
    class LargeRenderer:
        def render_thread(self, *args, **kwargs):
            return "finding body " * 10000

        def render_summary(self, *args, **kwargs):
            return "summary body " * 10000

    path = tmp_path / "saved-run"
    report = publish(
        ado,
        path,
        subj=subject(DELTA),
        result=PublishableResult([_finding()], "render-id", "APPROVE", commenter=LargeRenderer()),
    )
    assert report.ok
    for thread in ado.threads:
        content = thread["comments"][0]["content"]
        assert len(content) <= 100000
        assert [url.path.rsplit("/", 1)[-1] for _, url in _commit_links(content)] == [
            DELTA.effective_base_sha,
            SOURCE,
        ]
        assert publication_envelope(content)["runId"] == opaque_run_id(path.name)
        assert publication_envelope(content)["reviewScope"] == DELTA.to_dict()
        parsed = ElementTree.fromstring(f"<root>{content}</root>")
        codes = [node.text for node in parsed.findall("code")]
        if thread["status"] == 4:
            assert codes == [path.name, f'roundtable report "{path.name}" --open']
        else:
            assert codes == [f"{path.name}/agents/Analyst/response.md"]
            footer = parsed.find("sub")
            assert footer is not None
            assert _commit_links(footer.text or "") == _commit_links(content)
        assert parsed[-1].tag == "code" and parsed[-1].tail is None


@pytest.mark.parametrize("bundle", ["inspectorx", "buddies"])
@pytest.mark.parametrize("mode", ["pr", "branch"])
@pytest.mark.parametrize("scope", [FULL, DELTA, ReviewScope("full", TARGET, "three-dot", TARGET)])
@pytest.mark.parametrize("complete", [True, False, None])
def test_scope_layout_uses_recorded_interval_without_hiding_headings(
    ado, tmp_path, monkeypatch, bundle, mode, scope, complete
):
    from tests.unit.configs.buddies.plugins.test_buddies_publish import _example, _project

    result = (
        _project([_example("judge")["claims"][0]], session_dir=str(tmp_path))
        if bundle == "buddies"
        else PublishableResult([_finding()], "renderer-session", "APPROVE")
    )
    subj = subject(scope) if mode == "pr" else branch_subject(scope)
    options = PublishOptions(pr_override="42") if mode == "branch" else PublishOptions()
    commenter = result.commenter or DefaultCommenter(get_configuration(resolve_bundle(bundle)))
    summary_heading = _visible_content(
        commenter.render_summary(
            tmp_path.name, result.verdict, result.all_findings, published=result.all_findings
        )
    ).splitlines()[0]
    scope_blocks = []

    def compose(content, scope_line, *, notices=()):
        scope_blocks.append((scope_line, tuple(notices)))
        return with_summary_scope(content, scope_line, notices=notices)

    monkeypatch.setattr(publish_flow, "with_summary_scope", compose)
    report = publish(
        ado,
        tmp_path,
        bundle=bundle,
        result=result,
        subj=subj,
        options=options,
        review_complete=complete,
    )
    assert report.ok
    owner = PublicationOwnership.from_subject(PR, subj, tmp_path.name)
    for thread in ado.threads:
        content = thread["comments"][0]["content"]
        visible = _visible_content(content)
        assert visible.startswith(("## ", "### "))
        links = _commit_links(content)
        assert [label for label, _ in links] == [scope.effective_base_sha[:12], SOURCE[:12]]
        assert [url.path.rsplit("/", 1)[-1] for _, url in links] == [
            scope.effective_base_sha,
            SOURCE,
        ]
        assert publication_envelope(content) == owner.to_dict()
        scope_line, notices = scope_blocks[0]
        if thread["status"] == 4:
            blocks = visible.split("\n\n")
            assert blocks[0] == summary_heading
            assert blocks[1] == f"**{scope_line}**"
            assert blocks[2 : 2 + len(notices)] == list(notices)
            assert len(notices) == int(scope.kind == "incremental") + int(complete is not True)
        else:
            blocks = visible.split("\n\n")
            assert blocks[-3] == f"<sub>{scope_line}</sub>"
            assert blocks[-2] == "---"
            assert _commit_links(blocks[-3]) == links


def test_scope_only_refresh_preserves_owned_finding_thread(ado, tmp_path):
    subj = branch_subject()
    owner = PublicationOwnership.from_subject(PR, subj, tmp_path.name)
    options = PublishOptions(pr_override="42")
    publish(ado, tmp_path, subj=subj, options=options)
    thread_id = ado.threads[0]["id"]
    content = ado.threads[0]["comments"][0]["content"]
    assert publication_envelope(content) == owner.to_dict()
    ado.threads[0]["comments"][0]["content"] = content.replace(
        f"<sub>{owner.reviewed_changes()}</sub>",
        tmp_path.name,
    )
    report = publish(ado, tmp_path, subj=subj, options=options)
    assert report.ok and report.results[0].thread_id == thread_id
    assert [method for method, _ in ado.writes].count("PATCH") == 1
    updated = ado.threads[0]["comments"][0]["content"]
    assert updated == content
    assert publication_envelope(updated) == owner.to_dict()


def test_dry_run_scope_matches_live_rendering(ado, tmp_path):
    output = tmp_path / "threads.json"
    preview = publish(
        ado,
        tmp_path,
        subj=subject(DELTA),
        options=PublishOptions(dry_run=True, out_path=str(output)),
    )
    assert preview.ok and ado.writes == []
    data = json.loads(output.read_text(encoding="utf-8"))
    live = publish(ado, tmp_path, subj=subject(DELTA))
    assert live.ok
    assert data["summary"] == ado.threads[-1]["comments"][0]["content"]
    assert data["threads"][0]["content"] == ado.threads[0]["comments"][0]["content"]


@pytest.mark.parametrize(
    ("host", "base_url"),
    [
        (None, "https://dev.azure.com/contoso"),
        ("dev.azure.com", "https://dev.azure.com/contoso"),
        ("contoso.visualstudio.com", "https://contoso.visualstudio.com"),
    ],
)
def test_reviewed_commit_links_encode_repository_segments(host, base_url):
    pr = PrReference(
        org="contoso",
        project="Example Project",
        repo_name="Example/Repo",
        pr_id=42,
        host=host,
    )
    owner = PublicationOwnership(pr, TARGET, SOURCE, FULL, opaque_run_id("run"))
    links = _commit_links(owner.reviewed_changes())
    assert [label for label, _ in links] == [FULL.effective_base_sha[:12], SOURCE[:12]]
    for (_, url), sha in zip(links, [FULL.effective_base_sha, SOURCE], strict=True):
        assert (url.scheme, url.netloc) == (urlsplit(base_url).scheme, urlsplit(base_url).netloc)
        assert unquote(url.path).endswith(f"/{pr.project}/_git/{pr.repo_name}/commit/{sha}")
        assert url.query == url.fragment == ""


def test_incremental_scope_adds_one_qualifier_without_changing_endpoints():
    full = PublicationOwnership(
        PR,
        PREVIOUS,
        SOURCE,
        ReviewScope("full", PREVIOUS, "three-dot", PREVIOUS),
        opaque_run_id("run"),
    )
    incremental = replace(full, scope=DELTA)
    text = full.reviewed_changes()
    delta_text = incremental.reviewed_changes()
    prefix, qualifier = delta_text.rsplit(" · ", 1)
    assert prefix == text
    assert qualifier.strip()


def test_adoption_v2_metadata_api_preserves_scope_and_opaque_run_identity(ado, tmp_path):
    from roundtable.adoption import ReviewRecord, parse_metadata_markers

    path = tmp_path / "saved-run"
    path.mkdir()
    record = ReviewRecord(
        session_id=opaque_run_id(path.name),
        schema_version=2,
        review_scope=DELTA,
        recorded_at="2026-09-09T00:00:00Z",
        organization="o",
        project="p",
        repository="r",
        pull_request_id=42,
        source_sha=SOURCE,
        base_sha=TARGET,
        tool_version="4.6.3",
        configuration_name="inspectorx",
        configuration_kind="shipped",
        graph_config_sha="abcdef",
        installation_source="feed",
        verdict="APPROVE",
        findings_available=True,
        counts=(),
        findings=(),
    )
    (path / "review-record.json").write_text(
        json.dumps({"record": record.to_dict()}), encoding="utf-8"
    )
    report = publish(
        ado,
        path,
        subj=subject(DELTA),
        options=PublishOptions(dry_run=True),
    )
    payload = json.loads((path / "threads.json").read_text(encoding="utf-8"))
    assert report.version_label == "Roundtable-v2-4.6.3-inspectorx-feed"
    assert parse_metadata_markers(payload["summary"]) == [record]
    assert publication_envelope(payload["summary"])["runId"] == record.session_id
    assert publication_envelope(payload["summary"])["reviewScope"] == DELTA.to_dict()
    assert ado.writes == []


def test_historical_unpublish_uses_same_hashes_and_never_fetches_freshness(ado, tmp_path):
    result = PublishableResult([_finding()], "render-id", "REJECT")
    path = tmp_path / "old-run"
    publish(ado, path, result=result)
    earlier = json.loads(json.dumps(ado.threads))
    publish(ado, tmp_path / "new-run", result=result)
    later = json.loads(json.dumps(ado.threads[2:]))

    report = run_unpublish(
        result,
        subject(),
        UnpublishOptions(),
        session_dir=str(path),
        artifacts_root=tmp_path,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
        iteration_fetcher=lambda pr: pytest.fail("historical unpublish must not fetch iterations"),
        pr_source_ref_fetcher=lambda pr: pytest.fail("historical unpublish must not fetch PR"),
    )
    assert report.ok and (report.matched, report.removed) == (2, 2)
    assert ado.threads[2:] == later
    assert [thread["status"] for thread in ado.threads[:2]] == [t["status"] for t in earlier]
    again = run_unpublish(
        result,
        subject(),
        UnpublishOptions(),
        session_dir=str(path),
        artifacts_root=tmp_path,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
    )
    assert again.ok and again.matched == 0 and again.results == []


def test_legacy_shared_semantic_hash_without_session_proof_is_refused(ado, tmp_path):
    legacy = subject()
    del legacy["reviewScope"]
    ado.threads = [
        {"id": 1, "comments": [{"id": 1, "content": "<!-- Roundtable:F-1:H=aaa111 -->"}]}
    ]
    before = json.loads(json.dumps(ado.threads))
    report = run_unpublish(
        PublishableResult([_finding()], "legacy-run", "REJECT"),
        legacy,
        UnpublishOptions(),
        session_dir=str(tmp_path / "legacy-run"),
        artifacts_root=tmp_path,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
    )
    assert not report.ok and report.ownership_refused == 1
    assert report.matched == 0 and report.warnings
    assert ado.threads == before and ado.writes == []


def test_legacy_retraction_never_treats_new_run_envelope_as_shared_hash(ado, tmp_path):
    owner = PublicationOwnership.from_subject(PR, subject(), "new-run")
    content, publication_hash = owner.wrap("finding", "F-1", "aaa111")
    # Even a colliding or copied legacy marker is not legacy session proof.
    content = content.replace(publication_hash, "aaa111")
    ado.threads = [{"id": 1, "comments": [{"id": 1, "content": content}]}]
    legacy = subject()
    legacy.pop("reviewScope")
    report = run_unpublish(
        PublishableResult([_finding()], "old-run", "REJECT"),
        legacy,
        UnpublishOptions(),
        session_dir=str(tmp_path / "old-run"),
        artifacts_root=tmp_path,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
    )
    assert report.ok and report.matched == 0 and report.results == []
    assert ado.writes == [] and ado.threads[0]["comments"][0]["content"] == content


def test_legacy_summary_mentioning_session_is_not_ownership(ado, tmp_path):
    content = "<!-- Roundtable:__summary__:H=aaa111 -->\nMentions old-run but belongs elsewhere."
    ado.threads = [{"id": 1, "comments": [{"id": 1, "content": content}]}]
    legacy = subject()
    legacy.pop("reviewScope")
    report = run_unpublish(
        PublishableResult([], "old-run", "REJECT"),
        legacy,
        UnpublishOptions(),
        session_dir=str(tmp_path / "old-run"),
        artifacts_root=tmp_path,
        poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
    )
    assert report.ok and report.matched == 0 and ado.writes == []


def test_publisher_reports_partial_snapshot_failure_and_forwards_saved_completion(
    ado, tmp_path, monkeypatch
):
    from roundtable.ado import sink
    from roundtable.decision import EXIT_ERROR

    path = tmp_path / "saved-run"
    path.mkdir()
    (path / "trace.json").write_text(
        json.dumps(
            {
                "subject": subject(),
                "diffStat": {"changedFiles": ["svc/x.cs"]},
                "reviewComplete": False,
            }
        ),
        encoding="utf-8",
    )
    plan = PublishableResult([_finding()], "render-id", "APPROVE")
    monkeypatch.setattr(sink, "_session_results_from_trace", lambda path: {})
    monkeypatch.setattr(sink, "_recorded_artifacts_root", lambda path: str(tmp_path))

    class Projector:
        def project(self, *args, **kwargs):
            return plan

    monkeypatch.setattr(sink, "get_projector", lambda name: Projector())
    reports = []

    def pipeline(result, subj, diff_stat, options, configuration, **kwargs):
        assert kwargs["review_complete"] is False
        report = run_publish(
            result,
            subj,
            diff_stat,
            options,
            configuration,
            **kwargs,
            poster_factory=lambda pr: PrThreadPoster(pr, transport=ado),
            metadata_fetcher=lambda pr: metadata(source="f" * 40) if ado.threads else metadata(),
            iteration_fetcher=lambda pr: [IterationRef(3, SOURCE, TARGET)],
            changes_fetcher=lambda *a: {},
        )
        reports.append(report)
        return report

    monkeypatch.setattr(sink, "run_publish", pipeline)
    outcome = AzureDevOpsPublisher().publish(str(path), PublishOptions())
    assert outcome.ok is False and outcome.exit_code == EXIT_ERROR
    assert reports[0].partial_error is not None
    assert outcome.message == reports[0].partial_error
    assert (reports[0].posted, reports[0].failed, reports[0].summary_status) == (1, 1, "posted")
    assert publication_envelope(ado.threads[-1]["comments"][0]["content"]) == (
        PublicationOwnership.from_subject(PR, subject(), path.name).to_dict()
    )


def test_publication_hash_binds_each_coordinate_and_scope_and_run():
    owner = PublicationOwnership.from_subject(PR, subject(), "run")
    changed = [
        replace(owner, pr=replace(PR, pr_id=99)),
        replace(owner, target_sha="e" * 40),
        replace(owner, source_sha="f" * 40),
        replace(owner, scope=DELTA),
        replace(owner, run_id=opaque_run_id("other-run")),
        replace(owner, review_mode="branch"),
    ]
    assert all(
        item.publication_hash("semantic") != owner.publication_hash("semantic") for item in changed
    )
    assert owner.publication_hash("different") != owner.publication_hash("semantic")


def test_recovery_does_not_accept_hash_from_another_envelope(ado):
    owner = PublicationOwnership.from_subject(PR, subject(), "run")
    content, hashed = owner.wrap("finding", "F-1", "semantic")
    wrong_owner = replace(owner, run_id=opaque_run_id("other"))
    wrong_content, _ = wrong_owner.wrap("finding", "F-1", "semantic")
    wrong_content = wrong_content.replace(wrong_owner.publication_hash("semantic"), hashed)

    class AmbiguousADO(MemoryADO):
        def request(self, method, *args, **kwargs):
            if method == "POST":
                self.threads = [{"id": 1, "comments": [{"id": 1, "content": wrong_content}]}]
                raise TransportError("timeout")
            return super().request(method, *args, **kwargs)

    transport = AmbiguousADO()
    result = PrThreadPoster(PR, transport=transport).publish(
        [PreparedComment("F-1", hashed, content)]
    )
    assert result[0].status == "failed" and result[0].detail == "timeout"
