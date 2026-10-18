"""Deterministic revision functions: no provider, network, or mutable run state."""

import json

from roundtable.plugins import register_enricher


def reviewer(snapshot, _sources, _entry):
    previous = snapshot.get("Challenger")
    pass_index = json.loads(previous.response)["pass"] + 1 if previous else 1
    return json.dumps({"pass": pass_index, "draft": f"revision-{pass_index}"})


def challenger(snapshot, _sources, _entry):
    pass_index = json.loads(snapshot["Reviewer"].response)["pass"]
    return json.dumps({"pass": pass_index, "needs_revision": pass_index < 2})


def summary(snapshot, _sources, _entry):
    return json.dumps(
        {
            "draft": json.loads(snapshot["Reviewer"].response)["draft"],
            "passes": json.loads(snapshot["Challenger"].response)["pass"],
        }
    )


register_enricher("cyclic_fixture_reviewer", reviewer)
register_enricher("cyclic_fixture_challenger", challenger)
register_enricher("cyclic_fixture_summary", summary)
