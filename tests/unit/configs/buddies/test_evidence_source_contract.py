"""Buddies reviewers share one per-finding evidence-source contract."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

import roundtable.configs.buddies as buddies
from roundtable.validation.gates import compile_validator

SCHEMAS = Path(buddies.__file__).parent / "schemas"
CONTRACT = yaml.safe_load((SCHEMAS / "_shared" / "evidence_source.schema.yaml").read_text("utf-8"))
REVIEWERS = ("bigoh", "countercase", "smellcheck", "taintcheck", "north_star", "redgreen")
FIELDS = {"kind", "basis", "reference", "startLine", "endLine", "operation"}


def _schema(name: str) -> dict[str, Any]:
    return yaml.safe_load((SCHEMAS / f"{name}.schema.yaml").read_text("utf-8"))


def _sources(name: str) -> dict[str, Any]:
    return _schema(name)["properties"]["findings"]["items"]["properties"]["evidence_sources"]


@pytest.mark.parametrize("name", REVIEWERS)
def test_every_reviewer_inlines_the_shared_evidence_source_shape(name: str) -> None:
    source_list = _sources(name)
    shared = CONTRACT["$defs"]["evidence_sources"]
    assert source_list["minItems"] == shared["minItems"] == 1
    assert source_list["uniqueItems"] is True
    assert source_list["items"]["additionalProperties"] is False
    assert source_list["items"]["required"] == shared["items"]["required"]
    assert set(source_list["items"]["properties"]) == FIELDS
    assert (
        source_list["items"]["properties"]["kind"]["enum"]
        == shared["items"]["properties"]["kind"]["enum"]
    )


@pytest.mark.parametrize("name", REVIEWERS)
def test_every_reviewer_requires_sources_and_examples_validate(name: str) -> None:
    schema = _schema(name)
    required = schema["properties"]["findings"]["items"]["required"]
    assert "evidence_sources" in required
    validator = compile_validator(schema, SCHEMAS)
    assert list(validator.iter_errors(copy.deepcopy(schema["examples"][0]))) == []


@pytest.mark.parametrize("name", REVIEWERS)
def test_missing_sources_are_rejected(name: str) -> None:
    schema = _schema(name)
    document = copy.deepcopy(schema["examples"][0])
    document["findings"][0].pop("evidence_sources")
    errors = list(compile_validator(schema, SCHEMAS).iter_errors(document))
    assert any(error.validator == "required" for error in errors)


@pytest.mark.parametrize("name", REVIEWERS)
def test_execution_sources_require_executed_basis_and_operation(name: str) -> None:
    schema = _schema(name)
    document = copy.deepcopy(schema["examples"][0])
    document["findings"][0]["evidence_sources"] = [
        {"kind": "execution", "basis": "inspected", "reference": "tests/unit"}
    ]
    errors = list(compile_validator(schema, SCHEMAS).iter_errors(document))
    assert errors
