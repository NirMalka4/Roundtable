from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from roundtable.ado.review_record import (
    RECORD_FILENAME,
    append_metadata,
    build_review_record,
    load_review_record,
    record_review,
    retry_record,
)
from roundtable.adoption import ReviewRecord, encode_metadata_marker, parse_metadata_markers
from roundtable.inputs import PrReference
from roundtable.types import REVIEW_SCOPE_KEY, ReviewScope, opaque_run_id


def _record() -> ReviewRecord:
    return ReviewRecord(
        session_id="session-1",
        recorded_at="2026-09-09T00:00:00Z",
        organization="contoso",
        project="ExampleProject",
        repository="Repo",
        pull_request_id=42,
        source_sha="s" * 40,
        base_sha="b" * 40,
        tool_version="4.6.3",
        configuration_name="buddies",
        configuration_kind="shipped",
        graph_config_sha="abcdef123456",
        installation_source="feed",
        verdict="APPROVE",
        findings_available=True,
        counts=(("all", 1),),
        findings=(),
    )


def _pr() -> PrReference:
    return PrReference("contoso", "ExampleProject", "ExampleRepo", 42)


class _Labels:
    def __init__(self, action: str = "added") -> None:
        self.labels = []
        self.action = action

    def apply_adoption_label(self, label: str) -> str:
        self.labels[:] = [label]
        return self.action


def test_record_persists_metadata_and_labels_without_posting_a_comment(tmp_path) -> None:
    labels = _Labels()

    report = record_review(
        _record(),
        _pr(),
        tmp_path,
        label_client_factory=lambda _pr: labels,
    )

    assert report.ok
    assert report.summary is None
    assert labels.labels == ["Roundtable-v1-4.6.3-buddies-feed"]
    state = json.loads((tmp_path / RECORD_FILENAME).read_text(encoding="utf-8"))
    assert state["status"] == "complete"
    assert state["summary"] is None
    assert state["record"] == _record().to_dict()


def test_recording_failure_persists_retryable_intent(tmp_path) -> None:
    report = record_review(
        _record(),
        _pr(),
        tmp_path,
        label_client_factory=lambda _pr: _Labels("failed"),
    )

    state = json.loads((tmp_path / RECORD_FILENAME).read_text(encoding="utf-8"))
    assert not report.ok
    assert state["status"] == "failed"
    assert state["record"]["sessionId"] == "session-1"
    assert state["failureReason"] == "label recording failed"


def test_retry_reuses_persisted_record_and_is_idempotent(tmp_path) -> None:
    record_review(
        _record(),
        _pr(),
        tmp_path,
        label_client_factory=lambda _pr: _Labels("failed"),
    )
    labels = _Labels()

    report = retry_record(
        tmp_path,
        label_client_factory=lambda _pr: labels,
    )

    assert report.ok
    assert report.summary is None
    assert labels.labels == ["Roundtable-v1-4.6.3-buddies-feed"]


def test_projectorless_external_configuration_records_partial(monkeypatch, tmp_path) -> None:
    result = SimpleNamespace(
        scheduler=SimpleNamespace(results={}),
        persist=SimpleNamespace(session_dir=tmp_path / "session-1"),
        verdict=SimpleNamespace(verdict="APPROVE"),
        counts={"all": 3},
    )
    configuration = SimpleNamespace(
        identity={"kind": "external"},
        projector=None,
        name="custom",
        fingerprint="abc",
    )

    record = build_review_record(
        result,
        _pr(),
        {"sourceSha": "s", "baseSha": "b"},
        configuration,
        source="local",
    )

    assert not record.findings_available
    assert record.findings == ()
    assert record.counts == (("all", 3),)


def test_configured_projector_supplies_normalized_findings(monkeypatch, tmp_path) -> None:
    finding = SimpleNamespace(
        id="RG-1",
        severity="medium",
        category="non_blocking",
        source_agents=("redgreen", "api"),
    )
    projector = SimpleNamespace(
        project=lambda *_args, **_kwargs: SimpleNamespace(
            all_findings=[finding],
            counts={"all": 1},
        )
    )
    monkeypatch.setattr("roundtable.ado.review_record.get_projector", lambda _name: projector)
    result = SimpleNamespace(
        scheduler=SimpleNamespace(results={}),
        persist=SimpleNamespace(session_dir=tmp_path / "session-1"),
        verdict=SimpleNamespace(verdict="APPROVE_WITH_SUGGESTIONS"),
        counts={"all": 9},
    )
    configuration = SimpleNamespace(
        identity={"kind": "shipped"},
        projector="claims",
        name="buddies",
        fingerprint="abc",
    )

    record = build_review_record(
        result,
        _pr(),
        {"sourceSha": "s", "baseSha": "b"},
        configuration,
        source="feed",
    )

    assert record.findings_available
    assert record.findings[0].agents == ("api", "redgreen")
    assert record.counts == (("all", 1),)


def _scope(kind: str) -> ReviewScope:
    if kind == "full":
        return ReviewScope("full", "b" * 40, "three-dot", "a" * 40)
    return ReviewScope("incremental", "c" * 40, "two-dot", "c" * 40, opaque_run_id("parent"))


@pytest.mark.parametrize("kind", ["full", "incremental"])
def test_scoped_completed_pr_review_builds_v2_from_exact_verified_subject(tmp_path, kind) -> None:
    result = SimpleNamespace(
        scheduler=SimpleNamespace(results={}),
        persist=SimpleNamespace(session_dir=tmp_path / "session-1"),
        verdict=SimpleNamespace(verdict="APPROVE"),
        counts={"all": 3},
    )
    configuration = SimpleNamespace(
        identity={"kind": "external"},
        projector=None,
        name="custom",
        fingerprint="abc",
    )
    subject = {"sourceSha": "d" * 40, "baseSha": "b" * 40, REVIEW_SCOPE_KEY: _scope(kind).to_dict()}
    record = build_review_record(
        result,
        _pr(),
        subject,
        configuration,
        source="local",
        now=datetime(2026, 9, 9, tzinfo=UTC),
    )
    assert record.to_dict() == {
        **_record().to_dict(),
        "sessionId": opaque_run_id("session-1"),
        "recordedAt": "2026-09-09T00:00:00Z",
        "repository": "ExampleRepo",
        "sourceSha": "d" * 40,
        "toolVersion": record.tool_version,
        "configurationName": "custom",
        "configurationKind": "external",
        "graphConfigSha": "abc",
        "installationSource": "local",
        "counts": {"all": 3},
        "findingsAvailable": False,
        "schemaVersion": 2,
        REVIEW_SCOPE_KEY: _scope(kind).to_dict(),
    }
    subject[REVIEW_SCOPE_KEY]["effectiveBaseSha"] = "e" * 40
    assert record.review_scope == _scope(kind)


@pytest.mark.parametrize(
    "subject",
    [
        {"baseSha": "b" * 40, "sourceSha": "d" * 40, REVIEW_SCOPE_KEY: None},
        {"baseSha": "b" * 40, "sourceSha": "d" * 40, REVIEW_SCOPE_KEY: {"kind": "full"}},
        {"baseSha": "a" * 40, "sourceSha": "d" * 40, REVIEW_SCOPE_KEY: _scope("full").to_dict()},
        {
            "baseSha": "b" * 40,
            "sourceSha": "short",
            REVIEW_SCOPE_KEY: _scope("incremental").to_dict(),
        },
    ],
)
def test_present_invalid_subject_scope_is_not_silently_downgraded_to_v1(subject) -> None:
    with pytest.raises(ValueError):
        build_review_record(None, _pr(), subject, None)


@pytest.mark.parametrize("version", [1, 2])
def test_saved_record_version_and_snapshot_survive_write_load_retry(
    tmp_path, monkeypatch, version
) -> None:
    record = (
        _record()
        if version == 1
        else replace(
            _record(),
            schema_version=2,
            source_sha="d" * 40,
            review_scope=_scope("incremental"),
            session_id=opaque_run_id("session-1"),
        )
    )
    failed = record_review(
        record,
        _pr(),
        tmp_path,
        label_client_factory=lambda _pr: _Labels("failed"),
    )
    assert not failed.ok
    assert load_review_record(tmp_path) == record
    monkeypatch.setattr("roundtable.ado.review_record.__version__", "99.0.0")
    labels = _Labels("present")
    retried = retry_record(tmp_path, label_client_factory=lambda _pr: labels)
    assert retried.ok
    assert retried.record == record
    assert labels.labels == [f"Roundtable-v{version}-4.6.3-buddies-feed"]
    state = json.loads((tmp_path / RECORD_FILENAME).read_text(encoding="utf-8"))
    assert state["record"] == record.to_dict()
    assert state["status"] == "complete"


@pytest.mark.parametrize("version", [1, 2])
def test_append_replaces_all_recognized_markers_without_losing_summary_text(version) -> None:
    v1 = _record()
    v2 = replace(v1, schema_version=2, source_sha="d" * 40, review_scope=_scope("full"))
    record = v1 if version == 1 else v2
    summary = f"Intro\n{encode_metadata_marker(v1)}\nKeep this\n{encode_metadata_marker(v2)}\nTail"
    rendered = append_metadata(summary, record)
    assert rendered == f"Intro\n\nKeep this\n\nTail\n\n{encode_metadata_marker(record)}"
    assert parse_metadata_markers(rendered) == [record]
    assert append_metadata(rendered, record) == rendered


@pytest.mark.parametrize("version", [1, 2])
def test_publication_session_reference_keeps_v1_behavior_but_does_not_change_v2_run_identity(
    version,
) -> None:
    record = (
        _record()
        if version == 1
        else replace(
            _record(),
            schema_version=2,
            source_sha="d" * 40,
            review_scope=_scope("incremental"),
            session_id=opaque_run_id("session-1"),
        )
    )
    published = parse_metadata_markers(
        append_metadata("Summary", record, session_reference="Repo/session-1")
    )[0]
    assert published == (replace(record, session_id="Repo/session-1") if version == 1 else record)
