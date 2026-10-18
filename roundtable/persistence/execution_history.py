"""Retained activation history and accounting, independent of final-node outputs."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import fields
from typing import TYPE_CHECKING, Any

from roundtable.backend import merge_usage

if TYPE_CHECKING:
    from roundtable.engine import Activation, RunResult


def accounting_outcomes(result: RunResult) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[Activation]] = defaultdict(list)
    final = result.results
    for activation in result.activations:
        groups[activation.node_key].append(activation)
    return {
        key: {
            "valid": final[key].valid if key in final else False,
            "gate": (
                final[key].gate
                if key in final
                else "skipped"
                if key in result.skipped_keys
                else "unfinished"
            ),
            "model": activations[-1].outcome.model,
            "observed_model": activations[-1].outcome.observed_model,
            "reasoning_effort": activations[-1].outcome.reasoning_effort,
            "submission_status": activations[-1].outcome.submission_status,
            "last_error": activations[-1].outcome.last_error,
            "usage": merge_usage(a.outcome.usage for a in activations),
            "attempts": sum(a.outcome.attempts for a in activations),
            "activation_attempts": [a.outcome.attempts for a in activations],
            "wall_clock_ms_total": sum(a.outcome.wall_clock_ms_total for a in activations),
            "tools_used": [tool for a in activations for tool in a.outcome.tools_used],
            # Attempt numbers restart within an invocation. Keep their activation
            # identity rather than renumbering retries or merging different passes.
            "attempts_detail": [
                {
                    **{f.name: getattr(detail, f.name) for f in fields(detail)},
                    "step_index": a.step_index,
                    "pass_index": a.pass_index,
                    "item_index": a.item_index,
                }
                for a in activations
                for detail in a.outcome.attempts_detail
            ],
        }
        for key, activations in groups.items()
    }


def execution_metadata(result: RunResult) -> dict[str, Any]:
    return {
        "steps": result.steps,
        "maxSteps": result.max_steps,
        "budgetHit": result.budget_hit,
        "complete": result.complete,
        "skippedKeys": sorted(result.skipped_keys),
        "finalizedKeys": sorted(result.results),
        "loops": [
            {
                "entry": loop.entry,
                "members": list(loop.members),
                "passes": loop.passes,
                "reason": loop.reason,
            }
            for loop in result.loop_exits
        ],
    }
