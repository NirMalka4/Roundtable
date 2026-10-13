"""Mixed-version collection and scope-aware analytics through the public facade."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from roundtable.adoption import (
    FindingRecord,
    ReviewRecord,
    encode_metadata_marker,
    query_jsonl,
    query_records,
    read_jsonl,
    render_html,
    write_report,
)
from roundtable.types import ReviewScope, opaque_run_id
from tests.unit.adoption.test_adoption_report import parse_report


@pytest.fixture
def records() -> tuple[ReviewRecord, ...]:
    legacy = ReviewRecord(
        session_id="legacy",
        recorded_at="2026-09-09T00:00:00Z",
        organization="contoso",
        project="ExampleProject",
        repository="Repo",
        pull_request_id=42,
        source_sha="d" * 40,
        base_sha="b" * 40,
        tool_version="4.6.3",
        configuration_name="buddies",
        configuration_kind="shipped",
        graph_config_sha="abc",
        installation_source="feed",
        verdict="APPROVE",
        findings_available=True,
        counts=(("all", 1),),
        findings=(FindingRecord("same-defect", "high", "correctness", ("api", "redgreen")),),
    )
    full = replace(
        legacy,
        session_id=opaque_run_id("full"),
        schema_version=2,
        review_scope=ReviewScope("full", "b" * 40, "three-dot", "a" * 40),
        verdict="REJECT",
    )
    incremental = replace(
        legacy,
        session_id=opaque_run_id("incremental"),
        schema_version=2,
        review_scope=ReviewScope("incremental", "c" * 40, "two-dot", "c" * 40, full.session_id),
    )
    return legacy, full, incremental


@pytest.mark.parametrize("review_scope", ["all", "full", "incremental", "legacy"])
@pytest.mark.parametrize(
    "metric,group_by", [("prs", "repository"), ("reviews", "verdict"), ("findings", "severity")]
)
def test_scope_filters_select_only_requested_runs(
    records, tmp_path, review_scope, metric, group_by
) -> None:
    source = tmp_path / "reviews.jsonl"
    source.write_text(
        "\n".join(json.dumps(record.to_dict()) for record in records), encoding="utf-8"
    )
    selected = (
        records
        if review_scope == "all"
        else (records[{"legacy": 0, "full": 1, "incremental": 2}[review_scope]],)
    )
    expected = query_records(selected, metric, group_by)
    assert query_jsonl(source, metric, group_by, review_scope=review_scope) == expected
    assert read_jsonl(source) == records
    if review_scope == "all":
        expected_groups = {
            "prs": [{"key": "Repo", "value": 1}],
            "reviews": [{"key": "APPROVE", "value": 2}, {"key": "REJECT", "value": 1}],
            "findings": [{"key": "high", "value": 3}],
        }
        assert expected["groups"] == expected_groups[metric]
    else:
        key = {"prs": "Repo", "reviews": selected[0].verdict, "findings": "high"}[metric]
        assert expected["groups"] == [{"key": key, "value": 1}]


@pytest.mark.parametrize("metric", ["prs", "reviews", "findings"])
def test_scope_grouping_never_fabricates_full_scope_for_v1(records, metric) -> None:
    assert query_records(records, metric, "reviewScope") == {
        "metric": metric,
        "groupBy": "reviewScope",
        "groups": [
            {"key": "full", "value": 1},
            {"key": "incremental", "value": 1},
            {"key": "legacy", "value": 1},
        ],
    }
    assert query_records((records[0],), metric, "reviewScope", review_scope="full")["groups"] == []


@pytest.mark.parametrize("operation", ["query", "render", "write"])
def test_unknown_scope_filter_fails_explicitly(records, tmp_path, operation) -> None:
    source = tmp_path / "reviews.jsonl"
    source.write_text(json.dumps(records[0].to_dict()), encoding="utf-8")
    with pytest.raises(ValueError):
        if operation == "query":
            query_records(records, "reviews", "verdict", review_scope="unknown")
        elif operation == "render":
            render_html(records, review_scope="unknown")
        else:
            write_report(source, tmp_path / "out.html", review_scope="unknown")


def test_report_distinguishes_scope_verdict_activity_and_occurrences(records, tmp_path) -> None:
    source = tmp_path / "reviews.jsonl"
    source.write_text(
        "\n".join(json.dumps(record.to_dict()) for record in records), encoding="utf-8"
    )
    rendered = write_report(source, tmp_path / "out.html").read_text(encoding="utf-8")
    report = parse_report(rendered)
    assert {
        card.find("span").text: card.find("strong").text
        for card in report.findall('.//div[@class="card"]')
    } == {
        "PRs with review activity": "1",
        "Review executions": "3",
        "Full review executions": "1",
        "Incremental executions": "1",
        "Legacy scope unknown": "1",
        "APPROVE executions": "2",
        "Finding occurrences": "3",
        "Finding projection coverage": "3/3",
    }
    queue = report.find('.//section[@class="panel wide"]')
    rows = [
        ["".join(cell.itertext()) for cell in row.findall("td")]
        for row in queue.findall("table/tbody/tr")
    ]
    assert rows == [
        [
            record.recorded_at,
            record.repository,
            str(record.pull_request_id),
            record.configuration_name,
            record.tool_version,
            kind,
            record.verdict,
            "high",
        ]
        for record, kind in [
            (records[1], "full"),
            (records[0], "legacy"),
            (records[2], "incremental"),
        ]
    ]


@pytest.mark.parametrize("review_scope", ["full", "incremental", "legacy"])
def test_report_scope_filter_applies_to_cards_breakdowns_and_queue(
    records, tmp_path, review_scope
) -> None:
    source = tmp_path / "reviews.jsonl"
    source.write_text(
        "\n".join(json.dumps(record.to_dict()) for record in records), encoding="utf-8"
    )
    rendered = write_report(source, tmp_path / "out.html", review_scope=review_scope).read_text(
        encoding="utf-8"
    )
    report = parse_report(rendered)
    record = records[{"legacy": 0, "full": 1, "incremental": 2}[review_scope]]
    cards = {
        card.find("span").text: card.find("strong").text
        for card in report.findall('.//div[@class="card"]')
    }
    assert cards == {
        "PRs with review activity": "1",
        "Review executions": "1",
        "Full review executions": str(int(review_scope == "full")),
        "Incremental executions": str(int(review_scope == "incremental")),
        "Legacy scope unknown": str(int(review_scope == "legacy")),
        "APPROVE executions": str(int(record.verdict == "APPROVE")),
        "Finding occurrences": "1",
        "Finding projection coverage": "1/1",
    }
    assert [
        ["".join(cell.itertext()) for cell in row.findall("td")]
        for row in report.findall('.//section[@class="panel wide"]/table/tbody/tr')
    ] == [
        [
            record.recorded_at,
            record.repository,
            str(record.pull_request_id),
            record.configuration_name,
            record.tool_version,
            review_scope,
            record.verdict,
            "high",
        ]
    ]
    breakdowns = {
        panel.find("h2").text: [
            [cell.text for cell in row.findall("td")] for row in panel.findall("table/tbody/tr")
        ]
        for panel in report.findall('.//section[@class="panel"]')
    }
    assert breakdowns == {
        "Reviews by repository": [[record.repository, "1"]],
        "Reviews by configuration": [[record.configuration_name, "1"]],
        "Reviews by acquisition source": [[record.installation_source, "1"]],
        "Reviews by version": [[record.tool_version, "1"]],
        "Reviews by verdict": [[record.verdict, "1"]],
        "Reviews by scope": [[review_scope, "1"]],
        "Finding occurrences by severity": [["high", "1"]],
        "Finding occurrences by category": [["correctness", "1"]],
        "Finding occurrences by agent": [["api", "1"], ["redgreen", "1"]],
    }


class _MixedTransport:
    def __init__(self, records, label_version: int, invalid_marker: str = "") -> None:
        self.records = records
        self.label_version = label_version
        self.invalid_marker = invalid_marker

    def request(self, method, url, *, headers, body, timeout):
        assert method == "GET"
        if "/repositories/Repo?" in url:
            payload = {"id": "repo-id", "name": "Repo"}
        elif "/pullrequests/42?" in url:
            payload = {"pullRequestId": 42}
        elif "/labels?" in url:
            payload = {"value": [{"name": f"Roundtable-v{self.label_version}-4.6.3-buddies-feed"}]}
        elif "/threads?" in url:
            content = "\n".join(
                encode_metadata_marker(record) for record in (*self.records, self.records[1])
            )
            payload = {"value": [{"comments": [{"content": content + "\n" + self.invalid_marker}]}]}
        else:
            raise AssertionError(url)
        return 200, json.dumps(payload)


@pytest.mark.parametrize("label_version", [1, 2])
@pytest.mark.parametrize(
    "invalid_marker",
    ["", "<!-- Roundtable-Metadata:v2:abc+123 -->", "<!-- Roundtable-Metadata:v3:e30 -->"],
)
def test_collection_reads_both_markers_with_either_label_and_retains_partial_diagnostics(
    records, label_version, invalid_marker
) -> None:
    from roundtable.ado import AzureDevOpsAdoptionCollector

    collector = AzureDevOpsAdoptionCollector(
        "contoso",
        "ExampleProject",
        transport=_MixedTransport(records, label_version, invalid_marker),
        auth_resolver=lambda: "Basic test",
    )
    result = collector.collect(repository="Repo", pull_request_id=42)
    assert set(result.records) == set(records)
    assert len(result.records) == 3
    assert [item["diagnostic"] for item in result.diagnostics] == (
        ["malformed-metadata"] if invalid_marker else []
    )
    assert [record.schema_version for record in read_collection(result.jsonl())].count(2) == 2


def read_collection(text: str) -> tuple[ReviewRecord, ...]:
    return tuple(ReviewRecord.from_dict(json.loads(line)) for line in text.splitlines())
