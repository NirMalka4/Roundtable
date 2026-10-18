"""All-activation accounting stays separate from final logical outputs."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from roundtable.application import run_configuration
from roundtable.backend import AgentUsage, BillingValue, FunctionBackend
from roundtable.backend import RunResult as BackendResult
from roundtable.engine import Engine, RunOptions, nodes
from roundtable.graph import Configuration
from roundtable.persistence import persist_session
from roundtable.reporting import build_report, load_report_model
from roundtable.review import run_review

ROOT = Path(__file__).parents[2] / "fixtures" / "cyclic_workflow"
APPROVE = {
    "verdict": "APPROVE",
    "verdictIcon": "ok",
    "reason": "synthetic",
    "counts": {"blocking": 0, "nonBlocking": 0, "all": 0, "security": 0},
}


def _config(*, finalizer=True, steps=None):
    agents = [
        {
            "key": "Loop",
            "kind": "llm",
            "emoji": "",
            "model": "mock",
            "system_prompt": {"instructions": "unused.md"},
            "edges": [{"from": "Loop", "backward": True, "max_iterations": 3}],
        },
    ]
    if finalizer:
        agents.append(
            {
                "key": "Summary",
                "kind": "reducer",
                "code_fn": "summary",
                "emoji": "",
                "edges": [{"from": "Loop"}],
            }
        )
    return Configuration.from_document(
        {
            "name": "history",
            "executor": "cyclic",
            "publisher": None,
            "sink_cardinality": "one",
            "agents": agents,
            **({"max_steps": steps} if steps else {}),
        },
        root=ROOT,
    )


@pytest.mark.parametrize("application", ["generic", "review"])
def test_applications_persist_every_pass_cost_attempt_and_projected_tool_once(
    tmp_path,
    monkeypatch,
    application,
):
    config = _config()
    secret = "synthetic-tool-secret-not-for-artifacts"
    calls = []

    def respond(request):
        calls.append(request)
        n = len(calls)
        return BackendResult(
            final_content=json.dumps({"pass": n}),
            tool_call_count=1,
            rounds=1,
            exit_code=0,
            token_usage=AgentUsage(
                output_tokens=10 * n,
                rounds=1,
                input_tokens=100 * n,
                billing=BillingValue.complete(n * 1_000_000_000, None),
            ),
            tools_used=["powershell"],
            tool_calls=[
                {
                    "name": "powershell",
                    "args": {"command": f"echo {secret}", "token": secret},
                    "ok": True,
                }
            ],
        )

    backend = FunctionBackend(respond)

    @contextmanager
    def provider(_):
        yield backend

    # The generic app resolves a named backend; bind its existing resolver locally.
    monkeypatch.setattr("roundtable.engine.core.backend_provider", lambda _: provider)
    monkeypatch.setattr(nodes, "get_enricher", lambda _: lambda *_: json.dumps(APPROVE))
    if application == "generic":
        run = run_configuration(
            config, {}, backend="synthetic", output_dir=tmp_path, session_id="history"
        )
        result, persisted = run.result, run.persist
    else:
        run = run_review(
            config=config, backend=backend, label="history", base_dir=tmp_path, session_id="history"
        )
        result, persisted = run.scheduler, run.persist
    trace = json.loads(persisted.trace_path.read_text())
    usage = json.loads((persisted.session_dir / "usage-summary.json").read_text())
    assert persisted.exit_code == 0
    assert result.complete
    assert result.results["Loop"].usage.output_tokens == 30  # Final, NOT accumulated.
    assert len(trace["agents"]) == 2
    assert next(a for a in trace["agents"] if a["agent"] == "Loop")["usage"]["outputTokens"] == 30
    assert [a["passIndex"] for a in trace["activations"]] == [1, 2, 3, None]
    assert [a["outcome"]["response"] for a in trace["activations"][:3]] == [
        '{"pass": 1}',
        '{"pass": 2}',
        '{"pass": 3}',
    ]
    assert trace["execution"] == {
        "steps": 4,
        "maxSteps": None,
        "budgetHit": False,
        "complete": True,
        "skippedKeys": [],
        "finalizedKeys": ["Loop", "Summary"],
        "loops": [{"entry": "Loop", "members": ["Loop"], "passes": 3, "reason": "iteration_limit"}],
    }
    assert trace["usage"]["outputTokens"] == 60
    assert trace["usage"]["inputTokens"] == 600
    assert trace["usage"]["billing"]["totalNanoAiu"] == 6_000_000_000
    assert usage["costRollup"]["outputTokens"] == 60
    assert usage["costRollup"]["billing"]["totalNanoAiu"] == 6_000_000_000
    row = next(a for a in usage["perAgent"] if a["agent"] == "Loop")
    assert row["attempts"] == 3 and row["toolCount"] == 3
    assert row["activationAttempts"] == [1, 1, 1]
    assert usage["validationTax"]["retriedAgents"] == []
    assert usage["validationTax"]["attemptsHistogram"] == {"1": 4}
    assert usage["performance"]["longestRetries"] == []
    assert [(a["attempt"], a["stepIndex"], a["passIndex"]) for a in row["attemptsDetail"]] == [
        (1, 0, 1),
        (1, 1, 2),
        (1, 2, 3),
    ]
    assert usage["toolUsage"]["builtin"]["powershell"] == {"calls": 3, "agents": 1}
    assert all(
        a["outcome"]["attemptsDetail"][0]["toolsInvoked"] == ["powershell"]
        for a in trace["activations"][:3]
    )
    for path in persisted.session_dir.rglob("*"):
        if path.is_file():
            assert secret not in path.read_text(encoding="utf-8"), path.name
    model = load_report_model(persisted.session_dir)
    assert [node.key for node in model.nodes] == ["Loop", "Summary"]
    loop = model.nodes[0]
    assert loop.response_md == '{"pass": 3}'
    assert len(loop.attempts_detail) == 3
    assert loop.output_tokens == 60
    assert loop.tool_stats == {"powershell": 3}
    rendered = build_report(persisted.session_dir)
    assert "iteration_limit" in rendered and "Ordered activation history" in rendered
    assert "Feedback: Loop -&gt; Loop" in rendered
    report = persisted.report_path.read_text()
    assert "Loop execution" in report and "iteration_limit" in report
    if application == "generic":
        assert report.count("### Loop\n") == 1


@pytest.mark.parametrize("application", ["generic", "review"])
def test_feedback_failure_is_incomplete_even_when_final_sink_is_valid(
    tmp_path, monkeypatch, application
):
    config = _config()
    backend = FunctionBackend(lambda _: BackendResult("", 0, 1, 1))

    @contextmanager
    def provider(_):
        yield backend

    monkeypatch.setattr("roundtable.engine.core.backend_provider", lambda _: provider)
    monkeypatch.setattr(nodes, "get_enricher", lambda _: lambda *_: json.dumps(APPROVE))
    if application == "generic":
        run = run_configuration(config, {}, backend="synthetic", output_dir=tmp_path)
        result, persisted = run.result, run.persist
        trace = json.loads(persisted.trace_path.read_text())
        assert trace["workflow"]["complete"] is False
    else:
        run = run_review(config=config, backend=backend, label="failure", base_dir=tmp_path)
        result, persisted = run.scheduler, run.persist
        trace = json.loads(persisted.trace_path.read_text())
        assert trace["reviewComplete"] is False
        assert run.verdict.verdict == "UNKNOWN"
        assert "Loop feedback unavailable" in run.verdict.reason
    assert result.results["Summary"].valid
    assert json.loads(result.results["Summary"].response) == APPROVE
    assert not result.complete and not result.budget_hit
    assert trace["execution"]["loops"][0]["reason"] == "feedback_unavailable"
    assert persisted.exit_code != 0
    assert "Run incomplete: loop feedback unavailable." in build_report(persisted.session_dir)


def test_review_reads_final_outcome_of_loop_only_forward_sink(tmp_path):
    calls = []

    def respond(request):
        calls.append(request)
        return BackendResult(json.dumps({**APPROVE, "pass": len(calls)}), 0, 1, 0)

    run = run_review(
        config=_config(finalizer=False),
        backend=FunctionBackend(respond),
        label="loop-only",
        base_dir=tmp_path,
    )
    assert run.scheduler.complete and len(calls) == 3
    assert run.verdict.verdict == "APPROVE" and run.exit_code == 0
    assert run.counts == APPROVE["counts"]
    assert set(run.scheduler.results) == {"Loop"}
    assert json.loads(run.scheduler.results["Loop"].response)["pass"] == 3
    trace = json.loads(run.persist.trace_path.read_text())
    assert trace["reviewComplete"] is True
    assert len(trace["agents"]) == 1 and len(trace["activations"]) == 3


@pytest.mark.parametrize("state", ["skipped", "unfinished"])
def test_prior_pass_output_is_audit_only_in_reports(tmp_path, monkeypatch, state):
    config = Configuration.from_document(
        {
            "name": "skip",
            "executor": "cyclic",
            "publisher": None,
            **({"max_steps": 4} if state == "unfinished" else {}),
            "agents": [
                {
                    "key": "Entry",
                    "kind": "code",
                    "code_fn": "entry",
                    "emoji": "",
                    "edges": [{"from": "Join", "backward": True, "max_iterations": 2}],
                },
                {
                    "key": "Branch",
                    "kind": "code",
                    "code_fn": "branch",
                    "emoji": "",
                    "edges": [{"from": "Entry", "when": {"field": "pass", "equals": 1}}],
                },
                {
                    "key": "Join",
                    "kind": "reducer",
                    "code_fn": "join",
                    "emoji": "",
                    "edges": [{"from": "Entry"}, {"from": "Branch", "required": False}],
                },
            ],
        },
        root=ROOT,
    )

    def entry(snapshot, *_):
        n = json.loads(snapshot["Join"].response)["pass"] + 1 if "Join" in snapshot else 1
        return json.dumps({"pass": n})

    functions = {
        "entry": entry,
        "branch": lambda *_: '"prior-branch-output"',
        "join": lambda snapshot, *_: snapshot["Entry"].response,
    }
    monkeypatch.setattr(nodes, "get_enricher", functions.get)
    result = Engine("mock", options=RunOptions(concurrency=1)).run(config, {})
    # Branch is skipped in pass 2; the unfinished case exhausts on Entry before Join.
    persisted = persist_session(
        tmp_path,
        session_id="s",
        agent_outcomes=result.results,
        configuration=config,
        run_result=result,
    )
    dump = persisted.session_dir / "agents" / "Branch"
    dump.mkdir(parents=True)
    (dump / "response.md").write_text('"prior-branch-output"')
    (dump / "context.md").write_text("stale context")
    model = load_report_model(persisted.session_dir)
    branch = next(node for node in model.nodes if node.key == "Branch")
    assert branch.valid is None
    assert branch.gate == ("skipped" if state == "skipped" else "unfinished")
    assert branch.response_md is None and branch.context_md is None
    assert "Branch" not in result.results
    trace = json.loads(persisted.trace_path.read_text())
    assert '"prior-branch-output"' in [
        a["outcome"]["response"] for a in trace["activations"] if a["nodeKey"] == "Branch"
    ]
    assert all(a["agent"] != "Branch" for a in trace["agents"])
    assert not json.loads((persisted.session_dir / "raw_results.json").read_text()).get("Branch")
    assert "prior-branch-output" not in build_report(persisted.session_dir)
    if state == "skipped":
        entry_dump = persisted.session_dir / "agents" / "Entry"
        entry_dump.mkdir()
        (entry_dump / "context.md").write_text("## Context from Join [REQUIRED]\nfeedback")
        model = load_report_model(persisted.session_dir)
        assert ("Join", "Entry") not in {(edge.src, edge.dst) for edge in model.edges}
        assert model.feedback_edges == [
            {
                "from": "Join",
                "to": "Entry",
                "active": True,
                "budget": None,
                "maxIterations": 2,
                "when": None,
            }
        ]


def test_legacy_artifacts_load_without_execution_or_feedback_fields(tmp_path):
    (tmp_path / "trace.json").write_text(
        json.dumps(
            {
                "sessionId": "legacy",
                "agents": [{"agent": "Old", "valid": True, "response": "original"}],
            }
        )
    )
    (tmp_path / "graph.json").write_text(
        json.dumps(
            {
                "version": 1,
                "agents": [{"key": "Old", "runtime": "deterministic"}],
            }
        )
    )
    model = load_report_model(tmp_path)
    assert model.execution == {} and model.activations == [] and model.feedback_edges == []
    assert [(n.key, n.valid) for n in model.nodes] == [("Old", True)]
    rendered = build_report(tmp_path)
    assert "<!DOCTYPE html>" in rendered and '"Old"' in rendered
