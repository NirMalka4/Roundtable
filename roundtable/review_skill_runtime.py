"""Package-owned deterministic operations used by the installed review skill."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from roundtable.inputs import ReplayError, load_replay_session
from roundtable.settings import resolve_artifact_path
from roundtable.types import REVIEW_SCOPE_KEY, ReviewScope

from .updater import runtime_argv


def _repo(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if not (path / ".git").exists():
        raise ValueError(f"not a Git repository: {path}")
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=path,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "git status failed")
    if result.stdout:
        raise ValueError(
            "repository is dirty; commit the intended change first because the review uses "
            "base...HEAD"
        )
    return path


def _is_ado_pr_url(value: str) -> bool:
    parsed = urlparse(value)
    host = parsed.netloc.lower()
    path = parsed.path.lower()
    ado_host = host == "dev.azure.com" or host.endswith(".visualstudio.com")
    return parsed.scheme == "https" and ado_host and "/_git/" in path and "/pullrequest/" in path


def plan_review(args: argparse.Namespace) -> list[str]:
    """Validate one supported review request and return its exact runtime argv."""
    static = [label for label in ("file", "module", "function") if getattr(args, label) is not None]
    if static:
        raise ValueError(
            f"static {', '.join(static)} scope is unsupported; review a PR or committed branch diff"
        )

    selected = sum(value is not None for value in (args.pr, args.input_from)) + bool(
        args.repo and args.pr is None
    )
    if selected != 1:
        raise ValueError("choose exactly one input: --pr, local --repo/--base, or --input-from")

    command = [*runtime_argv(), "review"]
    since_review = getattr(args, "since_review", None)
    if since_review and args.input_from:
        raise ValueError("--since-review cannot be combined with --input-from")
    if args.input_from:
        if args.repo or args.base:
            raise ValueError("--input-from cannot be combined with --repo or --base")
        session = Path(args.input_from).expanduser().resolve()
        try:
            load_replay_session(session)
        except ReplayError as error:
            raise ValueError(f"incomplete replay session: {error}") from error
        if args.publish:
            raise ValueError("--publish is supported only for PR reviews")
        command.extend(["--input-from", str(session)])
    elif args.pr:
        if args.repo:
            raise ValueError("a PR URL must not be combined with --repo")
        if args.base:
            raise ValueError("--base cannot be combined with --pr")
        if not _is_ado_pr_url(args.pr):
            raise ValueError("--pr must be a full Azure DevOps PR URL")
        command.extend(["--pr", args.pr])
        if args.publish:
            command.append("--publish")
    else:
        if args.publish:
            raise ValueError("--publish is supported only for PR reviews")
        command.append(str(_repo(args.repo)))
        if args.base:
            command.extend(["--base-branch", args.base])

    if since_review:
        baseline = resolve_artifact_path(since_review).resolve()
        try:
            load_replay_session(baseline)
        except ReplayError as error:
            raise ValueError(f"incomplete since-review baseline: {error}") from error
        command.extend(["--since-review", str(baseline)])
    command.extend(["--config", "buddies"])
    return command


def add_plan_review_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--expected-version")
    parser.add_argument("--pr")
    parser.add_argument("--repo")
    parser.add_argument("--base")
    parser.add_argument("--input-from")
    parser.add_argument("--since-review")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--file")
    parser.add_argument("--module")
    parser.add_argument("--function")


def _judge_payload(trace: dict[str, Any]) -> dict[str, Any]:
    for agent in trace.get("agents") or []:
        if not isinstance(agent, dict):
            continue
        response = agent.get("response")
        if not isinstance(response, str):
            continue
        try:
            payload = json.loads(response)
        except ValueError:
            continue
        if (
            isinstance(payload, dict)
            and isinstance(payload.get("verdict"), dict)
            and isinstance(payload.get("claims"), list)
        ):
            return payload
    raise ValueError("trace contains no parseable Buddies Judge payload")


ADDRESS_BY_ADJUDICATION: dict[tuple[str, str], str] = {
    ("upheld", "high"): "yes",
    ("upheld", "medium"): "yes",
    ("upheld", "low"): "optional",
    ("insufficient_evidence", "medium"): "investigate",
    ("insufficient_evidence", "low"): "investigate",
    ("rejected", "none"): "no",
    ("not_applicable", "none"): "no",
}


def _adjudication(claim: dict[str, Any]) -> tuple[str, str]:
    return str(claim.get("disposition")), str(claim.get("severity"))


def _claim_warnings(claim: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    disposition, severity = _adjudication(claim)
    if (disposition, severity) not in ADDRESS_BY_ADJUDICATION:
        warnings.append(f"unrecognized adjudication {disposition}/{severity}")
    if disposition == "upheld" and not claim.get("evidence"):
        warnings.append("upheld claim has no evidence")
    return warnings


def claim_brief(claim: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": claim.get("id"),
        "title": claim.get("title"),
        "primarySourceFindingId": claim.get("primary_source_finding_id"),
        "address": ADDRESS_BY_ADJUDICATION.get(_adjudication(claim), "investigate"),
        "disposition": claim.get("disposition"),
        "severity": claim.get("severity"),
        "criterion": claim.get("criterion"),
        "reason": claim.get("reason"),
        "evidence": claim.get("evidence") or [],
        "warnings": _claim_warnings(claim),
    }


def build_verdict_brief(session: Path) -> dict[str, Any]:
    """Build an actionability brief from one completed persisted session."""
    trace_path = session.expanduser().resolve() / "trace.json"
    try:
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"could not read completed session trace: {error}") from error
    if not isinstance(trace, dict):
        raise ValueError("completed session trace must be a JSON object")
    payload = _judge_payload(trace)
    verdict = payload["verdict"]
    label = trace.get("verdict")
    counts = trace.get("counts")
    if not isinstance(label, str) or not label:
        raise ValueError("completed session trace carries no derived verdict label")
    if not isinstance(counts, dict):
        raise ValueError("completed session trace carries no derived verdict counts")
    claims = [claim_brief(claim) for claim in payload["claims"] if isinstance(claim, dict)]
    raw_scope = (trace.get("subject") or {}).get(REVIEW_SCOPE_KEY)
    scope = ReviewScope.from_dict(raw_scope) if raw_scope is not None else None
    return {
        "session": str(session.expanduser().resolve()),
        "verdict": {
            "label": label,
            "counts": counts,
            "intent": verdict.get("intent"),
            "summary": verdict.get("summary"),
        },
        "claims": claims,
        REVIEW_SCOPE_KEY: scope.to_dict() if scope else None,
        "coverageNote": (
            "Delta only; not full-PR approval and does not resolve earlier findings"
            if scope and scope.kind == "incremental"
            else "Full captured snapshot"
            if scope
            else "Legacy scope unspecified"
        ),
        "warnings": [] if claims else ["Judge adjudicated no claims"],
    }
