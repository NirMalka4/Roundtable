"""Read saved publication inputs without importing a platform adapter."""

import json
from pathlib import Path
from typing import Any

from roundtable.types import REVIEW_COMPLETE_KEY


def read_session_trace(session_dir: str | Path) -> dict[str, Any]:
    trace = json.loads((Path(session_dir) / "trace.json").read_text(encoding="utf-8"))
    if not isinstance(trace, dict):
        raise ValueError("saved session trace must be an object")
    return trace


def session_results_from_trace(session_dir: str) -> dict:
    trace_agents = _trace_agent_records(session_dir)
    raw_path = Path(session_dir) / "raw_results.json"
    if raw_path.exists():
        data = json.loads(raw_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                key: {**trace_agents.get(key, {}), **value} if isinstance(value, dict) else value
                for key, value in data.items()
            }
    return _trace_agent_records(session_dir, tolerant=False)


def _trace_agent_records(session_dir: str, *, tolerant: bool = True) -> dict:
    try:
        trace = read_session_trace(session_dir)
    except (OSError, ValueError):
        if not tolerant:
            raise
        return {}
    results: dict = {}
    for agent in trace.get("agents", []):
        if not isinstance(agent, dict) or not isinstance(agent.get("agent"), str):
            continue
        record = {"response": agent.get("response", "")}
        record.update(
            {f: agent[f] for f in ("valid", "gate", "attempts", "attemptsDetail") if f in agent}
        )
        results[agent["agent"]] = record
    return results


def read_subject(session_dir: str) -> tuple[dict | None, dict | None]:
    try:
        trace = read_session_trace(session_dir)
    except (OSError, ValueError):
        return None, None
    subject, diff_stat = trace.get("subject"), trace.get("diffStat")
    return (
        subject if isinstance(subject, dict) else None,
        diff_stat if isinstance(diff_stat, dict) else None,
    )


def recorded_artifacts_root(session_dir: str) -> str | None:
    try:
        trace = read_session_trace(session_dir)
    except (OSError, ValueError):
        return None
    provenance = trace.get("provenance")
    effective = provenance.get("effectiveConfig") if isinstance(provenance, dict) else None
    if isinstance(effective, list):
        for item in effective:
            if isinstance(item, dict) and item.get("name") == "artifacts_dir":
                value = item.get("value")
                return value if isinstance(value, str) and value else None
    return None


def review_complete(session_dir: str) -> bool | None:
    try:
        complete = read_session_trace(session_dir).get(REVIEW_COMPLETE_KEY)
    except (OSError, ValueError):
        return None
    return complete if isinstance(complete, bool) else None
