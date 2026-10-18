from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from roundtable import artifact_worker, cli
from roundtable.decision import EXIT_ABORTED, EXIT_ERROR
from roundtable.delivery import (
    PublicationTarget,
    PublishOptions,
    PublishOutcome,
    PublishRequest,
    RetractRequest,
    UnpublishOptions,
)
from roundtable.github import GitHubError, GitHubPublisher

from .conftest import PR_URL, TARGET_REF_PATH


@pytest.fixture
def adapter_session(tmp_path, subject, configuration, plan, monkeypatch):
    import roundtable.github.publisher as adapter

    (tmp_path / "trace.json").write_text(
        json.dumps(
            {
                "subject": subject,
                "reviewComplete": True,
                "provenance": {
                    "effectiveConfig": [{"name": "artifacts_dir", "value": str(tmp_path.parent)}]
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(adapter, "get_configuration", lambda: configuration)
    monkeypatch.setattr(
        adapter,
        "get_projector",
        lambda _: SimpleNamespace(project=lambda *_a, **_k: plan),
    )
    return tmp_path


@pytest.mark.parametrize(
    "failure", ["failed", "ambiguous", "partial", "live-target-drift", "live-target-unavailable"]
)
def test_public_publisher_failure_exit_codes_and_resumable_results(
    adapter_session,
    client,
    failure,
):
    if failure == "partial":
        client.after_post = lambda current: current.metadata["head"].update(sha="d" * 40)
    elif failure == "live-target-drift":
        client.after_post = lambda current: current.refs[TARGET_REF_PATH]["object"].update(
            sha="d" * 40
        )
    elif failure == "live-target-unavailable":

        def inaccessible(current):
            current.ref_error = GitHubError("synthetic read failure", status=403)

        client.after_post = inaccessible
    else:
        client.post_error = GitHubError(
            "synthetic write failure",
            status=422 if failure == "failed" else None,
            ambiguous=failure == "ambiguous",
        )
    result = GitHubPublisher(client).publish(
        PublishRequest(
            adapter_session,
            PublicationTarget("github", PR_URL),
            PublishOptions(),
        )
    )
    assert not result.ok and result.exit_code == EXIT_ERROR
    report = json.loads((adapter_session / "github-publish-results.json").read_text())
    assert report["ok"] is False
    if failure in {"partial", "live-target-drift", "live-target-unavailable"}:
        assert "Partial/stale" in report["partial_error"]
        assert {r["status"] for r in report["results"]} == {"posted"}
    else:
        assert [r["status"] for r in report["results"]] == [failure] + ["not-attempted"] * 4


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("failure", ["stale", "unavailable", "invalid"])
def test_public_publisher_refuses_unverified_live_target_with_aborted_exit(
    adapter_session,
    client,
    dry_run,
    failure,
):
    if failure == "stale":
        client.refs[TARGET_REF_PATH]["object"]["sha"] = "d" * 40
        expected = "saved head/live target snapshot is not current"
    elif failure == "unavailable":
        client.ref_error = GitHubError("synthetic read failure", status=403)
        expected = "Cannot verify live GitHub target ref"
    else:
        client.refs[TARGET_REF_PATH] = {}
        expected = "invalid live GitHub target ref"
    outcome = GitHubPublisher(client).publish(
        PublishRequest(
            adapter_session,
            PublicationTarget("github", PR_URL),
            PublishOptions(dry_run=dry_run),
        )
    )
    assert not outcome.ok and outcome.exit_code == EXIT_ABORTED and expected in outcome.message
    assert client.comments == {"review": [], "issue": []}
    assert not (adapter_session / "threads.json").exists()
    assert not (adapter_session / "github-publish-results.json").exists()


@pytest.mark.parametrize(
    "failure", ["missing-provenance", "missing-plan", "aborted-plan", "wrong-target"]
)
def test_public_publisher_blocks_invalid_sessions_before_network(
    adapter_session,
    client,
    failure,
    plan,
    monkeypatch,
):
    import roundtable.github.publisher as adapter

    target = PublicationTarget("github", PR_URL)
    if failure == "missing-provenance":
        (adapter_session / "trace.json").write_text("{}", encoding="utf-8")
    elif failure == "wrong-target":
        target = PublicationTarget("github", "https://github.com/other/repo/pull/7")
    else:
        rejected = (
            None if failure == "missing-plan" else replace(plan, abort_reason="parity failed")
        )
        monkeypatch.setattr(
            adapter,
            "get_projector",
            lambda _: SimpleNamespace(project=lambda *_a, **_k: rejected),
        )
    result = GitHubPublisher(client).publish(
        PublishRequest(adapter_session, target, PublishOptions())
    )
    assert not result.ok and result.exit_code == EXIT_ABORTED
    expected = {
        "missing-provenance": "provenance is missing",
        "missing-plan": "no projectable",
        "aborted-plan": "parity failed",
        "wrong-target": "PR mismatch",
    }
    assert expected[failure] in result.message
    assert client.calls == []


def test_public_target_case_variants_are_same_canonical_PR(adapter_session, client):
    publisher = GitHubPublisher(client)
    target = PublicationTarget("github", "https://github.com/CONTOSO/examplerepo/pull/7")
    assert publisher.publish(PublishRequest(adapter_session, target, PublishOptions())).ok
    assert publisher.retract(RetractRequest(adapter_session, target, UnpublishOptions())).ok
    assert client.comments == {"review": [], "issue": []}


@pytest.mark.parametrize(
    "operation,options",
    [
        ("publish", PublishOptions(min_severity="medium", dry_run=True)),
        ("unpublish", UnpublishOptions(dry_run=True)),
    ],
)
def test_artifact_worker_dispatches_neutral_options_for_saved_github_bundle(
    monkeypatch,
    tmp_path,
    operation,
    options,
):
    from dataclasses import asdict

    from roundtable.bundle import ENV_VAR

    monkeypatch.setenv(ENV_VAR, "preserve-after-test")
    monkeypatch.setattr(
        artifact_worker,
        "resolve_session_configuration",
        lambda _: SimpleNamespace(root=tmp_path),
    )
    requests = []

    def dispatch(session, actual):
        requests.append((session, actual))
        return PublishOutcome(True, 0).exit_code

    monkeypatch.setattr(cli, f"_run_{operation}_for_session", dispatch)
    assert artifact_worker.main([operation, str(tmp_path), json.dumps(asdict(options))]) == 0
    assert requests == [(str(tmp_path), options)]
