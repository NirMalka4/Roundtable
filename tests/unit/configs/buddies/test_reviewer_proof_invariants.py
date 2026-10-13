"""Mechanically expressible reviewer proof requirements stay enforced."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

SCHEMAS = Path("roundtable/configs/buddies/schemas")


def _document(name: str) -> tuple[dict, Draft202012Validator]:
    schema = yaml.safe_load((SCHEMAS / f"{name}.schema.yaml").read_text("utf-8"))
    return copy.deepcopy(schema["examples"][0]), Draft202012Validator(schema)


def _invalid(name: str, mutate) -> bool:
    document, validator = _document(name)
    mutate(document["findings"][0])
    return bool(list(validator.iter_errors(document)))


def test_bigoh_requires_cost_and_verified_caller_anchors() -> None:
    assert _invalid(
        "bigoh",
        lambda finding: finding["anchors"].__setitem__(
            slice(None), [a for a in finding["anchors"] if a["role"] != "cost"]
        ),
    )
    assert _invalid(
        "bigoh",
        lambda finding: finding["anchors"].__setitem__(
            slice(None), [a for a in finding["anchors"] if a["role"] != "hot-caller"]
        ),
    )


def test_countercase_requires_contract_and_demonstrated_reach() -> None:
    assert _invalid(
        "countercase",
        lambda finding: finding["anchors"].__setitem__(
            slice(None), [a for a in finding["anchors"] if a["role"] != "contract"]
        ),
    )
    assert _invalid(
        "countercase",
        lambda finding: finding["anchors"].__setitem__(
            slice(None), [a for a in finding["anchors"] if a["role"] != "reach"]
        ),
    )


def test_taintcheck_requires_entry_and_sink() -> None:
    for role in ("entry", "sink"):
        assert _invalid(
            "taintcheck",
            lambda finding, role=role: finding["anchors"].__setitem__(
                slice(None), [a for a in finding["anchors"] if a["role"] != role]
            ),
        )


def test_redgreen_requires_a_gap_anchor_not_only_a_requirement() -> None:
    assert _invalid(
        "redgreen",
        lambda finding: finding.__setitem__(
            "anchors",
            [
                {
                    "filePath": "docs/requirements.md",
                    "startLine": 1,
                    "endLine": 1,
                    "role": "requirement",
                }
            ],
        ),
    )


@pytest.mark.parametrize(
    ("dimension", "roles"),
    [
        ("DRY", ["duplicate-site"]),
        ("PATTERN", ["smell-site"]),
        ("STANDARDS", ["smell-site"]),
        ("DOC-DRIFT", ["contradicting-doc-line"]),
    ],
)
def test_smellcheck_dimension_specific_anchors(dimension: str, roles: list[str]) -> None:
    def mutate(finding):
        finding["dimension"] = dimension
        finding["anchors"] = [
            {
                "filePath": "src/a.py",
                "startLine": index + 1,
                "endLine": index + 1,
                "role": role,
            }
            for index, role in enumerate(roles)
        ]

    assert _invalid("smellcheck", mutate)


def test_north_star_keeps_changed_artifact_requirement() -> None:
    assert _invalid(
        "north_star",
        lambda finding: finding.__setitem__(
            "anchors",
            [
                {
                    "source": "work-item",
                    "filePath": None,
                    "startLine": None,
                    "endLine": None,
                    "excerpt": "AB#1",
                }
            ],
        ),
    )
