"""Opt-in mock session for an authorized synthetic GitHub PR; never publishes.

The normal CLI acquires the actual snapshot and runs the shipped Buddies graph,
schema validation, completeness checks, persistence and projector. Only the
existing mock's stub producer is scoped to deterministic acceptance evidence.
No saved artifact, provenance field, gate or graph is edited.
"""

from __future__ import annotations

import argparse
import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch


def fixture_stub(original, source_path: str):
    def build(agent: str, **kwargs):
        output = original(agent, **kwargs)
        if agent == "redgreen":
            template = output["findings"][0]
            output["intent"] = "SYNTHETIC adapter acceptance; no model inspected this code."
            output["findings"] = []
            for identity, start, end, severity in (
                ("RG-01", 4, 4, "high"),
                ("RG-02", 9, 10, "medium"),
                ("RG-03", 5, 5, "low"),
                ("RG-04", 100000, 100000, "high"),
            ):
                item = deepcopy(template)
                item.update(
                    id=identity,
                    title=f"Synthetic adapter acceptance {identity}",
                    severity=severity,
                    evidence="inferred",
                    reasoning="Mock-only transport fixture; not a real defect or executed test.",
                    anchors=[
                        {
                            "filePath": source_path,
                            "startLine": start,
                            "endLine": end,
                            "role": "untested-path",
                        }
                    ],
                    evidence_sources=[
                        {
                            "kind": "repository_code",
                            "basis": "inspected",
                            "reference": source_path,
                            "startLine": start,
                            "endLine": end,
                        }
                    ],
                )
                item["remediation"].update(
                    rationale="Synthetic fixture, not an actionable remediation.",
                    proposal="Do not apply: mock adapter acceptance evidence only.",
                    illustration="assert True  # synthetic, not executed",
                    language="python",
                    checks=[
                        {
                            "filePath": source_path,
                            "startLine": start,
                            "endLine": end,
                            "observation": "Synthetic fixture coordinates, not model evidence.",
                        }
                    ],
                    limitations=["Mock only; no test was executed and no real defect is claimed."],
                )
                output["findings"].append(item)
        elif "findings" in output:
            output["findings"] = []
        if agent == "Judge":
            severities = {"RG-01": "high", "RG-02": "medium", "RG-03": "low", "RG-04": "high"}
            for claim in output["claims"]:
                primary = claim["primary_source_finding_id"]
                claim["severity"] = next(
                    value for key, value in severities.items() if primary.endswith(key)
                )
                claim["title"] = "Synthetic adapter acceptance; not a real code finding"
        if agent == "RemedyScout":
            # Withhold mock drafts on their own explicit limitation; do not
            # invent successful view/tool evidence to qualify a remediation.
            output["decisions"] = []
            context = kwargs.get("validation_context") or {}
            for raw in (context.get("upstream_responses") or {}).values():
                try:
                    dossier = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(dossier, dict):
                    continue
                for row in dossier.get("eligible_remediations", []):
                    output["decisions"].append(
                        {
                            "claim_id": row["claim"]["id"],
                            "primary_source_finding_id": row["primary_source_finding_id"],
                            "decision": "withhold",
                            "reason": "The draft is explicitly synthetic and must not be applied.",
                            "evidence": [
                                {
                                    "source": "draft",
                                    "component": "proposal",
                                    "excerpt": row["reviewer_finding"]["remediation"]["proposal"],
                                    "observation": "The proposal explicitly prohibits applying this mock draft.",
                                }
                            ],
                        }
                    )
        return output

    return build


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pr", required=True, help="authorized synthetic GitHub.com PR; read/fetch only"
    )
    parser.add_argument("--artifacts-dir", required=True)
    parser.add_argument(
        "--path",
        default="src/calculator.py",
        help="synthetic source path with RIGHT diff lines 4 and 9-10",
    )
    parser.add_argument(
        "--since-review", help="optional completed mock baseline at the same target"
    )
    args = parser.parse_args(argv)
    # Import after --help parsing. This helper is checkout-local, not an installed command.
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from roundtable import cli
    from roundtable.backend import build_valid_stub
    from roundtable.github import parse_change_request

    if parse_change_request(args.pr) is None:
        parser.error("--pr must be a full GitHub.com PR URL")
    command = [
        "review",
        "--pr",
        args.pr,
        "--simulate",
        "--config",
        "buddies",
        "--artifacts-dir",
        args.artifacts_dir,
    ]
    if args.since_review:
        command.extend(["--since-review", args.since_review])
    with patch(
        "roundtable.backend.mock_runner.build_valid_stub", fixture_stub(build_valid_stub, args.path)
    ):
        return cli.main(command)


if __name__ == "__main__":
    raise SystemExit(main())
