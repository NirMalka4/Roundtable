from __future__ import annotations

import base64
import json
from dataclasses import replace
from pathlib import Path

import pytest

from roundtable.adoption import (
    MAX_LABEL_LENGTH,
    AdoV1Codec,
    AdoV2Codec,
    FindingRecord,
    ReviewRecord,
    classify_installation_source,
    encode_label,
    encode_metadata_marker,
    parse_label,
    parse_metadata_markers,
)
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
        tool_version="4.6.3+dev",
        configuration_name="Buddies",
        configuration_kind="shipped",
        graph_config_sha="abcdef1234567890",
        installation_source="local",
        verdict="APPROVE_WITH_SUGGESTIONS",
        findings_available=True,
        counts=(("all", 1),),
        findings=(FindingRecord("RG-1", "medium", "non_blocking", ("api", "redgreen")),),
    )


@pytest.mark.parametrize("version", ["4.6.3", "4.6.3+dev", "4.7.0rc1", "1!4.6.3.post1"])
def test_current_label_round_trips_pep440_versions(version: str) -> None:
    label = encode_label(version, "Inspector X", "feed", graph_config_sha="abcdef")

    parsed = parse_label(label)

    assert parsed is not None
    assert (parsed.version, parsed.configuration, parsed.installation_source) == (
        version,
        "inspector-x",
        "feed",
    )


def test_label_truncates_external_name_with_fingerprint_suffix() -> None:
    label = encode_label(
        "4.6.3",
        "An External Configuration " * 20,
        "local",
        graph_config_sha="0123456789abcdef",
    )

    assert len(label) == MAX_LABEL_LENGTH
    assert "-0123456789ab-local" in label
    assert parse_label(label) is not None


@pytest.mark.parametrize("label", ["Roundtable-4.6.3", "InspectorX-CLI-4.6.3"])
def test_pre_v1_labels_are_not_recognized(label: str) -> None:
    assert parse_label(label) is None


def test_metadata_marker_is_canonical_and_round_trips() -> None:
    marker = encode_metadata_marker(_record())

    assert "+" not in marker and "/" not in marker
    assert parse_metadata_markers(marker) == [_record()]
    payload = parse_metadata_markers(marker)[0].to_dict()
    assert payload["findings"][0]["agents"] == ["api", "redgreen"]


def _v2_record(kind: str = "full") -> ReviewRecord:
    scope = (
        ReviewScope("full", "b" * 40, "three-dot", "a" * 40)
        if kind == "full"
        else ReviewScope("incremental", "c" * 40, "two-dot", "c" * 40, opaque_run_id("parent"))
    )
    return replace(_record(), source_sha="d" * 40, schema_version=2, review_scope=scope)


def test_v1_wire_bytes_field_set_and_positional_constructor_remain_unchanged() -> None:
    record = _record()
    positional = ReviewRecord(
        record.session_id,
        record.recorded_at,
        record.organization,
        record.project,
        record.repository,
        record.pull_request_id,
        record.source_sha,
        record.base_sha,
        record.tool_version,
        record.configuration_name,
        record.configuration_kind,
        record.graph_config_sha,
        record.installation_source,
        record.verdict,
        record.findings_available,
        record.counts,
        record.findings,
        1,
        "azure_devops",
        None,
    )
    expected = (
        b'{"baseSha":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",'
        b'"configurationKind":"shipped","configurationName":"Buddies","counts":{"all":1},'
        b'"findings":[{"agents":["api","redgreen"],"category":"non_blocking","id":"RG-1",'
        b'"severity":"medium"}],"findingsAvailable":true,"graphConfigSha":"abcdef1234567890",'
        b'"installationSource":"local","organization":"contoso","project":"ExampleProject",'
        b'"pullRequestId":42,"recordedAt":"2026-09-09T00:00:00Z","repository":"Repo",'
        b'"schemaVersion":1,"sessionId":"session-1","sourceSha":"ssssssssssssssssssssssssssssssssssssssss",'
        b'"toolVersion":"4.6.3+dev","verdict":"APPROVE_WITH_SUGGESTIONS"}'
    )
    assert positional == record
    assert AdoV1Codec().encode(record) == expected
    assert AdoV1Codec().decode(expected) == record
    assert REVIEW_SCOPE_KEY not in record.to_dict()
    token = base64.urlsafe_b64encode(expected).decode("ascii").rstrip("=")
    assert encode_metadata_marker(record) == f"<!-- Roundtable-Metadata:v1:{token} -->"


@pytest.mark.parametrize("kind", ["full", "incremental"])
def test_v2_codec_and_marker_round_trip_exact_scope_and_snapshot(kind: str) -> None:
    record = _v2_record(kind)
    payload = record.to_dict()
    assert payload[REVIEW_SCOPE_KEY] == record.review_scope.to_dict()
    assert set(payload) == set(_record().to_dict()) | {REVIEW_SCOPE_KEY}
    assert (payload["baseSha"], payload["sourceSha"]) == ("b" * 40, "d" * 40)
    assert AdoV2Codec().decode(AdoV2Codec().encode(record)) == record
    marker = encode_metadata_marker(record)
    wire = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    token = base64.urlsafe_b64encode(wire).decode("ascii").rstrip("=")
    assert marker == f"<!-- Roundtable-Metadata:v2:{token} -->"
    assert parse_metadata_markers(marker) == [record]


@pytest.mark.parametrize("codec,record", [(AdoV1Codec(), _v2_record()), (AdoV2Codec(), _record())])
def test_version_specific_codecs_reject_other_versions(codec, record) -> None:
    with pytest.raises(ValueError):
        codec.encode(record)
    with pytest.raises(ValueError):
        codec.decode(json.dumps(record.to_dict()))


@pytest.mark.parametrize(
    "change",
    [
        {"schemaVersion": 3},
        {"schemaVersion": True},
        {"baseSha": "a" * 40},
        {"sourceSha": "short"},
        {"sourceSha": "A" * 40},
        {"pullRequestId": False},
        {"pullRequestId": True},
        {REVIEW_SCOPE_KEY: None},
        {REVIEW_SCOPE_KEY: {"kind": "full"}},
        {"unexpected": "field"},
    ],
)
def test_v2_rejects_unsupported_schema_invalid_scope_and_inconsistent_snapshot(change) -> None:
    with pytest.raises(ValueError):
        ReviewRecord.from_dict({**_v2_record().to_dict(), **change})


@pytest.mark.parametrize(
    "change",
    [
        {"comparison": "two-dot"},
        {"parentRunId": opaque_run_id("parent")},
        {"effectiveBaseSha": "short"},
        {"unexpected": "field"},
    ],
)
def test_v2_delegates_scope_validation_to_shared_contract(change) -> None:
    payload = _v2_record().to_dict()
    payload[REVIEW_SCOPE_KEY].update(change)
    with pytest.raises(ValueError):
        ReviewRecord.from_dict(payload)


@pytest.mark.parametrize(
    "change",
    [
        {"comparison": "three-dot"},
        {"parentRunId": None},
        {"parentRunId": "parent-session-path"},
        {"effectiveBaseSha": "a" * 40},
    ],
)
def test_v2_incremental_scope_contract_violations_are_not_accepted(change) -> None:
    payload = _v2_record("incremental").to_dict()
    payload[REVIEW_SCOPE_KEY].update(change)
    with pytest.raises(ValueError):
        ReviewRecord.from_dict(payload)


def test_v2_supports_full_64_digit_snapshot_commits() -> None:
    record = replace(
        _v2_record(),
        base_sha="b" * 64,
        source_sha="d" * 64,
        review_scope=ReviewScope("full", "b" * 64, "three-dot", "a" * 64),
    )
    assert parse_metadata_markers(encode_metadata_marker(record)) == [record]


def test_missing_v2_scope_and_v1_scope_extension_both_violate_wire_contract() -> None:
    missing = _v2_record().to_dict()
    missing.pop(REVIEW_SCOPE_KEY)
    extra = {**_record().to_dict(), REVIEW_SCOPE_KEY: _v2_record().review_scope.to_dict()}
    for payload in (missing, extra):
        with pytest.raises(ValueError):
            ReviewRecord.from_dict(payload)


@pytest.mark.parametrize(
    "change",
    [{"review_scope": None}, {"base_sha": "a" * 40}, {"source_sha": "short"}],
)
def test_v2_encoding_cannot_publish_an_unvalidated_snapshot(change) -> None:
    record = replace(_v2_record(), **change)
    with pytest.raises(ValueError):
        AdoV2Codec().encode(record)
    with pytest.raises(ValueError):
        encode_metadata_marker(record)


@pytest.mark.parametrize("version", [1, 3])
def test_marker_version_must_be_supported_and_agree_with_payload(version: int) -> None:
    marker = encode_metadata_marker(_v2_record()).replace(":v2:", f":v{version}:")
    with pytest.raises(ValueError):
        parse_metadata_markers(marker)


def test_invalid_marker_is_not_hidden_by_a_valid_one() -> None:
    text = encode_metadata_marker(_record()) + "\n<!-- Roundtable-Metadata:v2:abc+123 -->"
    with pytest.raises(ValueError):
        parse_metadata_markers(text)


@pytest.mark.parametrize("schema_version", [1, 2])
def test_supported_discovery_labels_round_trip_and_preserve_length_limit(schema_version) -> None:
    label = encode_label(
        "4.6.3+dev",
        "External name " * 30,
        "local",
        graph_config_sha="0123456789ab",
        schema_version=schema_version,
    )
    assert len(label) == MAX_LABEL_LENGTH
    parsed = parse_label(label)
    assert parsed.schema_version == schema_version
    assert parsed.installation_source == "local"
    readable_length = MAX_LABEL_LENGTH - len(
        f"Roundtable-v{schema_version}-4.6.3+dev--0123456789ab-local"
    )
    readable = ("external-name-" * 30)[:readable_length].rstrip("-")
    assert parsed.configuration == f"{readable}-0123456789ab"
    assert parse_label(label.replace(f"-v{schema_version}-", "-v3-")) is None


def test_encoding_rejects_unknown_label_version() -> None:
    with pytest.raises(ValueError):
        encode_label("4.6.3", "buddies", "feed", graph_config_sha="abc", schema_version=3)


@pytest.mark.parametrize(
    "marker",
    [
        "<!-- Roundtable-Metadata:v1:not-json -->",
        "<!-- Roundtable-Metadata:v1:e30 -->",
        "<!-- Roundtable-Metadata:v1:abc+123 -->",
    ],
)
def test_malformed_or_noncanonical_metadata_is_rejected(marker: str) -> None:
    with pytest.raises(ValueError, match="metadata"):
        parse_metadata_markers(marker)


class _Distribution:
    def __init__(self, direct_url: object = None) -> None:
        self.direct_url = direct_url

    def read_text(self, _filename: str) -> str | None:
        if self.direct_url is None:
            return None
        return json.dumps(self.direct_url)


@pytest.mark.parametrize(
    ("distribution", "package", "roots", "expected"),
    [
        (
            _Distribution(),
            Path("C:/venv/Lib/site-packages/roundtable"),
            ["C:/venv/Lib/site-packages"],
            "feed",
        ),
        (
            _Distribution({"url": "file:///C:/src/roundtable", "dir_info": {}}),
            Path("C:/venv/Lib/site-packages/roundtable"),
            ["C:/venv/Lib/site-packages"],
            "local",
        ),
        (
            _Distribution({"url": "file:///C:/tmp/roundtable.whl", "archive_info": {}}),
            Path("C:/venv/Lib/site-packages/roundtable"),
            ["C:/venv/Lib/site-packages"],
            "local",
        ),
        (
            _Distribution({"url": "https://example/repo.git", "vcs_info": {"vcs": "git"}}),
            Path("C:/venv/Lib/site-packages/roundtable"),
            ["C:/venv/Lib/site-packages"],
            "local",
        ),
        (
            _Distribution({"url": "file:///C:/src", "dir_info": {"editable": True}}),
            Path("C:/venv/Lib/site-packages/roundtable"),
            ["C:/venv/Lib/site-packages"],
            "local",
        ),
        (None, Path("C:/src/roundtable"), ["C:/venv/Lib/site-packages"], "local"),
    ],
)
def test_acquisition_source_uses_distribution_and_source_location(
    distribution, package: Path, roots: list[str], expected: str
) -> None:
    assert classify_installation_source(distribution, package, roots) == expected
