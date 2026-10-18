from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from roundtable.review_skill_runtime import (
    ADDRESS_BY_ADJUDICATION,
    claim_brief,
    runtime_argv,
)

ROOT = Path(__file__).resolve().parents[3]


def _run_skill_command(command: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "roundtable.cli", "skill", command, *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


def _run_planner(*args: str) -> subprocess.CompletedProcess[str]:
    return _run_skill_command("plan-review", *args)


def _run_brief(*args: str) -> subprocess.CompletedProcess[str]:
    return _run_skill_command("brief-verdict", *args)


def _committed_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "tracked.txt").write_text("committed\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=path, check=True)
    return path


def test_planner_emits_exact_buddies_argv_for_every_supported_mode(tmp_path):
    repo = _committed_repo(tmp_path / "Windows Path" / "repo")
    session = tmp_path / "frozen"
    session.mkdir()
    fetch = str(repo.resolve())
    normalized_fetch = repo.resolve().as_uri().lower()
    replay_context = {
        "version": 3,
        "producerVersion": "4.8.1",
        "gitPolicyVersion": 1,
        "repository": {
            "name": "repo",
            "fetchUrl": fetch,
            "normalizedRemoteUrl": normalized_fetch,
        },
        "revision": {
            "mode": "local",
            "sourceSha": "a" * 40,
            "baseSha": "b" * 40,
            "sourceBranch": "feature",
            "baseBranch": "main",
        },
        "providerIdentities": [],
        "changedFiles": ["tracked.txt"],
        "sessionHeader": "",
        "workspacePath": str(repo),
        "hintArtifact": None,
        "objectBundle": None,
    }
    (session / "replay-context.json").write_text(json.dumps(replay_context), encoding="utf-8")
    for name in ("source-payloads.json", "configuration.json", "trace.json"):
        (session / name).write_text("{}\n", encoding="utf-8")

    cases = [
        (
            ("--pr", "https://github.com/contoso/ExampleRepo/pull/42", "--publish"),
            [
                *runtime_argv(),
                "review",
                "--pr",
                "https://github.com/contoso/ExampleRepo/pull/42",
                "--publish",
                "--config",
                "buddies",
            ],
        ),
        (
            ("--pr", "https://dev.azure.com/org/project/_git/repo/pullrequest/42"),
            [
                *runtime_argv(),
                "review",
                "--pr",
                "https://dev.azure.com/org/project/_git/repo/pullrequest/42",
                "--config",
                "buddies",
            ],
        ),
        (
            (
                "--pr",
                "https://contoso.visualstudio.com/project/_git/repo/pullRequest/43",
            ),
            [
                *runtime_argv(),
                "review",
                "--pr",
                "https://contoso.visualstudio.com/project/_git/repo/pullRequest/43",
                "--config",
                "buddies",
            ],
        ),
        (
            ("--repo", str(repo), "--base", "origin/main"),
            [
                *runtime_argv(),
                "review",
                str(repo.resolve()),
                "--base-branch",
                "origin/main",
                "--config",
                "buddies",
            ],
        ),
        (
            ("--repo", str(repo)),
            [
                *runtime_argv(),
                "review",
                str(repo.resolve()),
                "--config",
                "buddies",
            ],
        ),
        (
            ("--input-from", str(session)),
            [
                *runtime_argv(),
                "review",
                "--input-from",
                str(session.resolve()),
                "--config",
                "buddies",
            ],
        ),
    ]

    for arguments, expected in cases:
        result = _run_planner(*arguments)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {"argv": expected}


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("--pr", "42"), "--pr must be a full Azure DevOps or GitHub.com PR URL"),
        (
            (
                "--pr",
                "https://dev.azure.com/org/project/_git/repo/pullrequest/42",
                "--repo",
                ".",
            ),
            "a PR URL must not be combined with --repo",
        ),
        (
            (
                "--pr",
                "https://dev.azure.com/org/project/_git/repo/pullrequest/42",
                "--base",
                "main",
            ),
            "--base cannot be combined with --pr",
        ),
        (
            (
                "--pr",
                "https://dev.azure.com/org/project/_git/repo/pullrequest/42",
                "--input-from",
                "session",
            ),
            "choose exactly one input",
        ),
        (("--input-from", "missing"), "incomplete replay session"),
        (("--input-from", "missing", "--publish"), "incomplete replay session"),
        (("--file", "roundtable/cli.py"), "static file scope is unsupported"),
        (("--module", "roundtable.cli"), "static module scope is unsupported"),
        (("--function", "roundtable.cli.main"), "static function scope is unsupported"),
    ],
)
def test_planner_rejects_unsupported_or_incomplete_requests(arguments, message):
    result = _run_planner(*arguments)

    assert result.returncode == 2
    assert message in result.stderr
    assert result.stdout == ""


def test_planner_rejects_dirty_repo_and_non_pr_publish(tmp_path):
    repo = _committed_repo(tmp_path / "repo")
    dirty = repo / "tracked.txt"
    dirty.write_text("dirty\n", encoding="utf-8")

    result = _run_planner("--repo", str(repo), "--base", "main")
    assert result.returncode == 2
    assert "repository is dirty; commit the intended change first" in result.stderr

    subprocess.run(["git", "checkout", "--", str(dirty)], cwd=repo, check=True)
    result = _run_planner("--repo", str(repo), "--base", "main", "--publish")
    assert result.returncode == 2
    assert "--publish is supported only for PR reviews" in result.stderr


def test_planner_preserves_explicit_incremental_baseline_and_full_override(tmp_path):
    session = tmp_path / "baseline"
    session.mkdir()
    replay = {
        "version": 3,
        "producerVersion": "4.8.1",
        "gitPolicyVersion": 1,
        "repository": {
            "name": "ExampleRepo",
            "fetchUrl": "https://dev.azure.com/contoso/ExampleProject/_git/ExampleRepo",
            "normalizedRemoteUrl": "dev.azure.com/contoso/exampleproject/examplerepo",
        },
        "revision": {
            "mode": "pr",
            "sourceSha": "a" * 40,
            "baseSha": "b" * 40,
            "sourceBranch": "feature",
            "baseBranch": "main",
        },
        "providerIdentities": [],
        "changedFiles": [],
        "sessionHeader": "",
        "workspacePath": str(tmp_path),
        "hintArtifact": None,
        "objectBundle": None,
    }
    (session / "replay-context.json").write_text(json.dumps(replay), encoding="utf-8")
    for name in ("source-payloads.json", "trace.json", "configuration.json"):
        (session / name).write_text("{}", encoding="utf-8")
    url = "https://dev.azure.com/contoso/ExampleProject/_git/ExampleRepo/pullrequest/42"
    incremental = _run_planner("--pr", url, "--since-review", str(session))
    assert incremental.returncode == 0, incremental.stderr
    assert json.loads(incremental.stdout)["argv"] == [
        *runtime_argv(),
        "review",
        "--pr",
        url,
        "--since-review",
        str(session.resolve()),
        "--config",
        "buddies",
    ]
    full = _run_planner("--pr", url)
    assert full.returncode == 0
    assert json.loads(full.stdout)["argv"] == [
        *runtime_argv(),
        "review",
        "--pr",
        url,
        "--config",
        "buddies",
    ]
    replay_attempt = _run_planner("--input-from", str(session), "--since-review", str(session))
    assert replay_attempt.returncode == 2
    assert replay_attempt.stdout == ""


def test_skill_commands_reject_runtime_version_mismatch():
    url = "https://dev.azure.com/contoso/ExampleProject/_git/ExampleRepo/pullrequest/42"

    result = _run_planner("--expected-version", "0.0.0", "--pr", url)

    assert result.returncode != 0
    assert "runtime-mismatch" in result.stderr
    assert result.stdout == ""


def _claim(
    claim_id: str,
    disposition: str,
    severity: str,
) -> dict:
    return {
        "id": claim_id,
        "source_finding_ids": ["reviewer::F-01"],
        "primary_source_finding_id": "reviewer::F-01",
        "title": f"{claim_id} title",
        "criterion": "functional_reliability",
        "disposition": disposition,
        "severity": severity,
        "reason": f"{claim_id} reason",
        "evidence": ["src/code.py:10 -- observation"] if disposition == "upheld" else [],
    }


def _trace(claims: list[dict], *, label: str, counts: dict | None = None) -> dict:
    """A session trace shaped like a real one: the run's derived verdict, then the Judge."""
    payload = {"verdict": {"summary": "A blocker remains."}, "claims": claims}
    return {
        "verdict": label,
        "counts": counts or {"blocking": 1, "nonBlocking": 3, "all": 4, "security": 0},
        "agents": [{"agent": "Judge", "response": json.dumps(payload), "valid": True}],
    }


def test_brief_verdict_maps_claims_to_action_guidance(tmp_path):
    session = tmp_path / "session"
    session.mkdir()
    trace = _trace(
        [
            _claim("J-01", "upheld", "high"),
            _claim("J-02", "upheld", "medium"),
            _claim("J-03", "upheld", "low"),
            _claim("J-04", "insufficient_evidence", "medium"),
            _claim("J-05", "rejected", "none"),
        ],
        label="REJECT",
    )
    (session / "trace.json").write_text(json.dumps(trace), encoding="utf-8")

    result = _run_brief(str(session))

    assert result.returncode == 0, result.stderr
    brief = json.loads(result.stdout)
    assert [claim["address"] for claim in brief["claims"]] == [
        "yes",
        "yes",
        "optional",
        "investigate",
        "no",
    ]
    assert brief["claims"][0]["primarySourceFindingId"] == "reviewer::F-01"
    assert brief["warnings"] == []


def test_brief_verdict_reports_the_runs_derived_label_and_counts(tmp_path):
    """The brief never re-derives a verdict; it reports the one the run published."""
    session = tmp_path / "session"
    session.mkdir()
    counts = {"blocking": 1, "nonBlocking": 5, "all": 6, "security": 0}
    trace = _trace([_claim("J-01", "upheld", "medium")], label="REJECT", counts=counts)
    (session / "trace.json").write_text(json.dumps(trace), encoding="utf-8")

    result = _run_brief(str(session))

    assert result.returncode == 0, result.stderr
    brief = json.loads(result.stdout)
    assert brief["verdict"]["label"] == "REJECT"
    assert brief["verdict"]["counts"] == counts


def test_brief_qualifies_incremental_approval_without_combining_prior_findings(tmp_path):
    from roundtable.types import ReviewScope, opaque_run_id

    session = tmp_path / "session"
    session.mkdir()
    trace = _trace([], label="APPROVE")
    scope = ReviewScope("incremental", "a" * 40, "two-dot", "a" * 40, opaque_run_id("R1"))
    trace["subject"] = {"sourceSha": "b" * 40, "reviewScope": scope.to_dict()}
    (session / "trace.json").write_text(json.dumps(trace), encoding="utf-8")
    result = _run_brief(str(session))
    assert result.returncode == 0, result.stderr
    brief = json.loads(result.stdout)
    assert brief["verdict"]["label"] == "APPROVE"
    assert brief["reviewScope"] == scope.to_dict()
    assert brief["claims"] == []


@pytest.mark.parametrize(("missing", "expected"), [("verdict", "label"), ("counts", "counts")])
def test_brief_verdict_refuses_a_session_without_a_derived_verdict(tmp_path, missing, expected):
    session = tmp_path / "session"
    session.mkdir()
    trace = _trace([_claim("J-01", "upheld", "medium")], label="REJECT")
    del trace[missing]
    (session / "trace.json").write_text(json.dumps(trace), encoding="utf-8")

    result = _run_brief(str(session))

    assert result.returncode == 2
    assert f"no derived verdict {expected}" in result.stderr


def test_brief_verdict_surfaces_claim_consistency_warnings_without_re_reviewing(tmp_path):
    session = tmp_path / "session"
    session.mkdir()
    # `high` requires `upheld`, so this pair is one no configuration adjudicates.
    claim = _claim("J-01", "insufficient_evidence", "high")
    claim["evidence"] = []
    trace = _trace([claim], label="REJECT")
    (session / "trace.json").write_text(json.dumps(trace), encoding="utf-8")

    result = _run_brief(str(session))

    assert result.returncode == 0, result.stderr
    brief = json.loads(result.stdout)
    assert brief["claims"][0]["warnings"] == [
        "unrecognized adjudication insufficient_evidence/high"
    ]
    assert brief["claims"][0]["address"] == "investigate"


def test_brief_verdict_address_map_covers_exactly_the_adjudicated_pairs():
    """The brief's actionability map and the bundle's ruling matrix share one vocabulary.

    The brief cannot import a bundle, so the two are pinned here instead. This is the
    guard that fails when a claim field or an enum value is added, removed, or renamed.
    """
    from roundtable.configs.buddies.plugins.verdict import RULING_MATRIX

    adjudicated = {
        (disposition, severity)
        for disposition, severities in RULING_MATRIX.items()
        for severity in severities
    }

    assert set(ADDRESS_BY_ADJUDICATION) == adjudicated


def test_brief_verdict_reads_no_field_the_judge_schema_forbids():
    """Every claim key the brief reads must be one the Judge schema actually defines."""
    import yaml

    schema_path = ROOT / "roundtable" / "configs" / "buddies" / "schemas" / "judge.schema.yaml"
    schema = yaml.safe_load(schema_path.read_text(encoding="utf-8"))
    defined = set(schema["properties"]["claims"]["items"]["properties"])

    brief = claim_brief(_claim("J-01", "upheld", "medium"))
    read_keys = {
        "primary_source_finding_id" if key == "primarySourceFindingId" else key for key in brief
    }

    assert read_keys - {"address", "warnings"} <= defined


def test_brief_verdict_rejects_incomplete_session(tmp_path):
    result = _run_brief(str(tmp_path / "missing"))

    assert result.returncode == 2
    assert "could not read completed session trace" in result.stderr
