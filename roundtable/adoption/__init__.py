"""Stable adoption analytics contracts."""

from pathlib import Path

from .codec import AdoV1Codec, AdoV2Codec
from .collector import AdoptionCollector, CollectionResult, collect_to, write_collection
from .model import (
    MAX_LABEL_LENGTH,
    SUPPORTED_SCHEMA_VERSIONS,
    AdoptionLabel,
    AdoptionRecord,
    FindingRecord,
    ReviewRecord,
    compact_summary,
    encode_label,
    encode_metadata_marker,
    finding_records,
    metadata_marker_texts,
    parse_label,
    parse_metadata_markers,
    strip_metadata_markers,
)
from .provider import AdoptionProvider, UnsupportedAdoptionOperation
from .query import query_jsonl, query_records, read_jsonl, render_table
from .report import render_html
from .report import write_report as _write_report
from .source import classify_installation_source, installation_source


def write_report(
    input_path: str | Path, output_path: str | Path, *, review_scope: str = "all"
) -> Path:
    from roundtable.ado import adoption_record_url

    return _write_report(
        input_path, output_path, link_resolver=adoption_record_url, review_scope=review_scope
    )


__all__ = [
    "MAX_LABEL_LENGTH",
    "SUPPORTED_SCHEMA_VERSIONS",
    "AdoV1Codec",
    "AdoV2Codec",
    "AdoptionCollector",
    "AdoptionLabel",
    "AdoptionProvider",
    "AdoptionRecord",
    "CollectionResult",
    "FindingRecord",
    "ReviewRecord",
    "UnsupportedAdoptionOperation",
    "classify_installation_source",
    "collect_to",
    "compact_summary",
    "encode_label",
    "encode_metadata_marker",
    "finding_records",
    "installation_source",
    "metadata_marker_texts",
    "parse_label",
    "parse_metadata_markers",
    "query_jsonl",
    "query_records",
    "read_jsonl",
    "render_html",
    "render_table",
    "strip_metadata_markers",
    "write_collection",
    "write_report",
]
