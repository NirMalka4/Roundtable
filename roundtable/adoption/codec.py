"""Strict, version-specific Azure DevOps adoption wire codecs."""

from __future__ import annotations

import json

from .model import AdoptionRecord, canonical_record


class AdoV1Codec:
    provider = "azure_devops"
    version = 1

    def encode(self, record: AdoptionRecord) -> bytes:
        if record.provider != self.provider or record.schema_version != self.version:
            raise ValueError(
                f"ADO v{self.version} codec requires an azure_devops schema-version {self.version} record"
            )
        return canonical_record(record)

    def decode(self, payload: bytes | str) -> AdoptionRecord:
        raw = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        record = AdoptionRecord.from_dict(json.loads(raw))
        if record.schema_version != self.version:
            raise ValueError(
                f"ADO v{self.version} codec requires an azure_devops schema-version {self.version} record"
            )
        return record


class AdoV2Codec(AdoV1Codec):
    """V2 adds a validated reviewScope; all other canonical encoding rules stay shared."""

    version = 2
