"""Public Engine/Configuration regressions for bounded whole-region execution."""

from __future__ import annotations

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock

import pytest
import yaml

from roundtable.backend import FunctionBackend
from roundtable.backend import RunResult as BackendResult
from roundtable.engine import Engine, RunOptions, default_agent_input, get_executor, nodes
from roundtable.graph import Configuration, Edge, entry_to_dict
from roundtable.review.agent_inputs import ReviewAgentInputBuilder
from roundtable.runtime import validate_agents

FIXTURE = Path(__file__).parents[2] / "fixtures" / "cyclic_workflow"


def _node(key, deps=(), *, kind="code", **kwargs):
    record = {
        "key": key,
        "emoji": "",
        "kind": kind,
        "edges": [{"from": dep} if isinstance(dep, str) else dep for dep in deps],
        **kwargs,
    }
    if kind in {"code", "reducer"}:
        record["code_fn"] = key
    return record


def _feedback(source, limit=3, **kwargs):
    return {"from": source, "backward": True, "max_iterations": limit, **kwargs}


def _configuration(records, *, executor="cyclic", **kwargs):
    return Configuration.from_document(
        {
            "name": "synthetic",
            "publisher": None,
            "sink_cardinality": "any",
            "executor": executor,
            "agents": records,
            **kwargs,
        },
        root=FIXTURE,
    )


def _engine(functions, monkeypatch, **options):
    monkeypatch.setattr(nodes, "get_enricher", functions.get)
    return Engine("mock", options=RunOptions(**options))


def _body(snapshot, key):
    return json.loads(snapshot[key].response)


@pytest.mark.parametrize(
    ("limit", "conditional", "expected", "reason"),
    [
        (3, False, 3, "iteration_limit"),
        (3, True, 2, "condition_false"),
        (1, True, 1, "iteration_limit"),
    ],
)
def test_total_pass_bound_and_final_consumers(monkeypatch, limit, conditional, expected, reason):
    edge = _feedback("Challenger", limit)
    if conditional:
        edge["when"] = {"field": "needs_revision", "equals": True}
    records = [
        _node("Source", kind="source"),
        _node("Reviewer", ("Source", edge)),
        _node("Challenger", ("Reviewer",)),
        # This consumer of the EARLY member must still wait for region closure.
        _node("Finalizer", ("Reviewer",)),
    ]
    config = _configuration(records)
    original = deepcopy(config)
    seen = []

    def reviewer(snapshot, sources, entry):
        assert sources == {"Source": "frozen"}
        previous = _body(snapshot, "Challenger") if "Challenger" in snapshot else None
        assert ("Challenger" in entry.dep_keys) is (previous is not None)
        seen.append(previous)
        return json.dumps({"pass": previous["pass"] + 1 if previous else 1})

    def challenger(snapshot, *_):
        n = _body(snapshot, "Reviewer")["pass"]
        return json.dumps({"pass": n, "needs_revision": n < 2})

    def finalizer(snapshot, *_):
        return json.dumps({"pass": _body(snapshot, "Reviewer")["pass"]})

    result = _engine(
        {"Reviewer": reviewer, "Challenger": challenger, "Finalizer": finalizer},
        monkeypatch,
        concurrency=2,
    ).run(config, {"Source": "frozen"})
    assert Counter(a.node_key for a in result.activations) == {
        "Source": 1,
        "Reviewer": expected,
        "Challenger": expected,
        "Finalizer": 1,
    }
    assert [
        _body(result.results, key)["pass"] for key in ("Reviewer", "Challenger", "Finalizer")
    ] == [expected] * 3
    assert result.execution_order == ["Source", "Reviewer", "Challenger", "Finalizer"]
    assert [(e.entry, e.passes, e.reason) for e in result.loop_exits] == [
        ("Reviewer", expected, reason)
    ]
    assert result.complete and not result.budget_hit
    assert seen == [None] + [{"pass": n, "needs_revision": n < 2} for n in range(1, expected)]
    assert [a.pass_index for a in result.activations if a.node_key == "Reviewer"] == list(
        range(1, expected + 1)
    )
    assert config == original


def test_complete_portable_fixture_runs_through_loader():
    config = Configuration.from_file(FIXTURE)
    result = Engine("mock").run(config, {"Source": "synthetic input"})
    assert json.loads(result.results["Summary"].response) == {"draft": "revision-2", "passes": 2}
    assert result.loop_exits[0].reason == "condition_false"
    assert result.steps == 6
    assert get_executor(config.executor).sinks(config.entries) == ["Summary"]


def test_static_doctor_uses_same_topology_rejection_as_runtime():
    config = Configuration.from_file(FIXTURE)
    assert validate_agents(FIXTURE / "prompts" / "Reviewer", config=config).errors == []
    entries = tuple(
        replace(entry, edges=(Edge("Source"), Edge("Challenger")))
        if entry.key == "Reviewer"
        else entry
        for entry in config.entries
    )
    invalid = replace(config, entries=entries, by_key={entry.key: entry for entry in entries})
    report = validate_agents(FIXTURE / "prompts" / "Reviewer", config=invalid)
    assert not report.ok
    expected = get_executor("cyclic").validate(entries)[0]
    assert "unmarked forward dependency cycle" in expected
    assert expected in report.errors


@pytest.mark.parametrize("review", [False, True])
def test_feedback_reaches_llm_injection_and_validation_with_fresh_sessions(review):
    records = [
        _node("Source", kind="source", delivery_label="## Git Context"),
        _node(
            "Reviewer",
            ("Source", _feedback("Challenger", 2)),
            kind="llm",
            model="mock",
            system_prompt={"instructions": "unused.md"},
        ),
        _node("Challenger", ("Reviewer",)),
    ]
    config = _configuration(records)
    builder = (
        ReviewAgentInputBuilder(config, "header", {}, (), None) if review else default_agent_input
    )
    requests = []

    def respond(request):
        requests.append(request)
        n = len(requests)
        return BackendResult(json.dumps({"pass": n}), 0, 1, 0)

    @contextmanager
    def provider(_):
        yield FunctionBackend(respond)

    # Use an actual deterministic handler for feedback, not a scheduler stub.
    from unittest.mock import patch

    with patch.object(
        nodes, "get_enricher", return_value=lambda snapshot, *_: snapshot["Reviewer"].response
    ):
        result = Engine(provider, options=RunOptions(agent_input_builder=builder)).run(
            config, {"Source": "synthetic-diff"}
        )
    assert result.complete
    assert len(requests) == 2
    assert "UNAVAILABLE" not in requests[0].prompt
    assert "Challenger" not in requests[0].validation_context["upstream_responses"]
    assert "synthetic-diff" in requests[0].prompt
    assert '{"pass": 1}' in requests[1].prompt
    assert requests[1].validation_context["upstream_responses"]["Challenger"] == '{"pass": 1}'
    assert requests[0].session_id and requests[1].session_id
    assert requests[0].session_id != requests[1].session_id


@pytest.mark.parametrize("review", [False, True])
def test_structured_retry_validates_effective_feedback_without_reusing_cross_pass_session(review):
    config = _configuration(
        [
            _node(
                "Loop",
                (_feedback("Loop", 2),),
                kind="llm",
                model="mock",
                system_prompt={"instructions": "unused.md"},
                output_schema="feedback.schema.yaml",
                ovg_gates=[{"gate": "json_schema"}],
            ),
        ]
    )
    builder = ReviewAgentInputBuilder(config, "", {}, (), None) if review else default_agent_input
    requests = []
    sessions = []
    attempts = Counter()

    def respond(request):
        requests.append(request)
        if request.session_id not in sessions:
            sessions.append(request.session_id)
        n = sessions.index(request.session_id) + 1
        attempts[request.session_id] += 1
        assert request.submission is not None
        # Validation receives the same current invocation inputs on a resumed turn.
        upstream = request.validation_context["upstream_responses"]
        assert upstream == ({} if n == 1 else {"Loop": '{"pass":1,"needs_revision":true}'})
        request.submission.submit(
            {"pass": n}
            if attempts[request.session_id] == 1
            else {"pass": n, "needs_revision": True}
        )
        return BackendResult("not the canonical structured response", 0, 1, 0)

    @contextmanager
    def provider(_):
        yield FunctionBackend(respond)

    result = Engine(provider, options=RunOptions(agent_input_builder=builder, max_attempts=2)).run(
        config, {}
    )
    assert result.complete
    assert len(requests) == 4 and len(sessions) == 2
    assert [r.session_id for r in requests] == [sessions[0], sessions[0], sessions[1], sessions[1]]
    assert result.results["Loop"].response == '{"pass":2,"needs_revision":true}'
    assert [a.outcome.attempts for a in result.activations] == [2, 2]
    assert [a.outcome.submission_status for a in result.activations] == ["accepted", "accepted"]


def test_parallel_join_waits_for_current_pass_and_external_consumers_wait_for_region(monkeypatch):
    config = _configuration(
        [
            _node("Entry", (_feedback("Join", 2),)),
            _node("Fast", ("Entry",)),
            _node("Slow", ("Entry",)),
            _node("Join", ("Fast", "Slow")),
            _node("Outside", ("Fast",)),
        ]
    )
    started = [Event(), Event()]
    released = [Event(), Event()]
    joins = []
    outside = []

    def entry(snapshot, *_):
        return json.dumps(
            {"pass": _body(snapshot, "Join")["pass"] + 1 if "Join" in snapshot else 1}
        )

    def slow(snapshot, *_):
        n = _body(snapshot, "Entry")["pass"]
        started[n - 1].set()
        assert released[n - 1].wait(10), "test did not release the blocked branch"
        return json.dumps({"pass": n})

    def join(snapshot, *_):
        fast, slow_value = _body(snapshot, "Fast"), _body(snapshot, "Slow")
        assert fast == slow_value
        joins.append(fast["pass"])
        return json.dumps(fast)

    def consumer(snapshot, *_):
        outside.append(_body(snapshot, "Fast")["pass"])
        return json.dumps(outside)

    engine = _engine(
        {
            "Entry": entry,
            "Fast": lambda snapshot, *_: snapshot["Entry"].response,
            "Slow": slow,
            "Join": join,
            "Outside": consumer,
        },
        monkeypatch,
        concurrency=2,
    )
    with ThreadPoolExecutor(max_workers=1) as driver:
        future = driver.submit(engine.run, config, {})
        try:
            assert started[0].wait(10)
            assert joins == [] and outside == []
            released[0].set()
            assert started[1].wait(10)
            assert joins == [1] and outside == []
        finally:
            for event in released:
                event.set()
        result = future.result(timeout=10)
    assert joins == [1, 2] and outside == [2]
    assert result.complete
    assert _body(result.results, "Join") == {"pass": 2}


def test_disjoint_parallel_and_sequential_self_loops_share_worker_cap(monkeypatch):
    config = _configuration(
        [
            _node("Source", kind="source"),
            _node("A", ("Source", _feedback("A", 3))),
            _node("B", ("Source", _feedback("B", 2))),
            _node("C", ("A", _feedback("C", 2))),
            _node("Final", ("B", "C")),
        ]
    )
    barrier = Barrier(2, timeout=10)
    lock = Lock()
    active = 0
    peak = 0
    seen_external = []

    def repeat(snapshot, _, entry):
        nonlocal active, peak
        n = _body(snapshot, entry.key)["pass"] + 1 if entry.key in snapshot else 1
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if entry.key in {"A", "B"} and n <= 2:
                barrier.wait()
            if entry.key == "C":
                seen_external.append(_body(snapshot, "A"))
            return json.dumps({"pass": n})
        finally:
            with lock:
                active -= 1

    result = _engine(
        {
            "A": repeat,
            "B": repeat,
            "C": repeat,
            "Final": lambda snapshot, *_: json.dumps([_body(snapshot, "B"), _body(snapshot, "C")]),
        },
        monkeypatch,
        concurrency=2,
    ).run(config, {"Source": "input"})
    assert result.complete and peak == 2
    assert Counter(a.node_key for a in result.activations) == {
        "Source": 1,
        "A": 3,
        "B": 2,
        "C": 2,
        "Final": 1,
    }
    assert seen_external == [{"pass": 3}] * 2
    assert _body(result.results, "Final") == [{"pass": 2}, {"pass": 2}]
    assert {(exit.entry, exit.passes, exit.reason) for exit in result.loop_exits} == {
        ("A", 3, "iteration_limit"),
        ("B", 2, "iteration_limit"),
        ("C", 2, "iteration_limit"),
    }


def test_final_pass_skip_does_not_resurrect_prior_output(monkeypatch):
    config = _configuration(
        [
            _node("Entry", (_feedback("Join", 2),)),
            _node("Branch", ({"from": "Entry", "when": {"field": "pass", "equals": 1}},)),
            _node("Join", ("Entry", {"from": "Branch", "required": False}), kind="reducer"),
            _node("Outside", ({"from": "Branch", "required": False},), kind="reducer"),
        ]
    )
    joined = []
    final_input = []

    def entry(snapshot, *_):
        return json.dumps(
            {"pass": _body(snapshot, "Join")["pass"] + 1 if "Join" in snapshot else 1}
        )

    def join(snapshot, *_):
        joined.append("Branch" in snapshot)
        return snapshot["Entry"].response

    def outside(snapshot, *_):
        final_input.append(
            default_agent_input(config.by_key["Outside"], snapshot, frozenset(config.by_key))
        )
        assert "Branch" not in snapshot
        return '{"final": true}'

    result = _engine(
        {
            "Entry": entry,
            "Branch": lambda *_: '"old-branch-secret"',
            "Join": join,
            "Outside": outside,
        },
        monkeypatch,
    ).run(config, {})
    assert joined == [True, False]
    assert result.complete
    assert set(result.results) == {"Entry", "Join", "Outside"}
    assert result.skipped_keys == {"Branch"}
    assert [a.outcome.response for a in result.activations if a.node_key == "Branch"] == [
        '"old-branch-secret"'
    ]
    assert final_input[0].context == ""
    assert final_input[0].validation_context["upstream_responses"] == {}


@pytest.mark.parametrize("review", [False, True])
def test_final_pass_skip_is_absent_from_llm_injection_and_validation(monkeypatch, review):
    config = _configuration(
        [
            _node("Entry", (_feedback("Join", 2),)),
            _node("Branch", ({"from": "Entry", "when": {"field": "pass", "equals": 1}},)),
            _node("Join", ("Entry", {"from": "Branch", "required": False}), kind="reducer"),
            _node(
                "Outside",
                ("Branch",),
                kind="llm",
                model="mock",
                system_prompt={"instructions": "unused.md"},
            ),
        ]
    )

    def entry(snapshot, *_):
        return json.dumps(
            {"pass": _body(snapshot, "Join")["pass"] + 1 if "Join" in snapshot else 1}
        )

    functions = {
        "Entry": entry,
        "Branch": lambda *_: '"prior-pass-only"',
        "Join": lambda snapshot, *_: snapshot["Entry"].response,
    }
    monkeypatch.setattr(nodes, "get_enricher", functions.get)
    requests = []

    def respond(request):
        requests.append(request)
        return BackendResult('"degraded-final"', 0, 1, 0)

    @contextmanager
    def provider(_):
        yield FunctionBackend(respond)

    builder = ReviewAgentInputBuilder(config, "", {}, (), None) if review else default_agent_input
    result = Engine(provider, options=RunOptions(agent_input_builder=builder)).run(config, {})
    assert result.results["Outside"].response == '"degraded-final"'
    assert "Branch" not in result.results
    assert len(requests) == 1
    assert "prior-pass-only" not in requests[0].prompt
    assert "Branch" not in requests[0].validation_context["upstream_responses"]
    if review:
        assert "Context from Branch [REQUIRED — UNAVAILABLE]" in requests[0].prompt


@pytest.mark.parametrize("response", ["not json", "[]", "null", '"text"', "true", "42"])
def test_conditional_feedback_requires_json_object_without_invalidating_downstream(
    monkeypatch, response
):
    config = _configuration(
        [
            _node(
                "Entry",
                (_feedback("Feedback", when={"field": "needs_revision", "equals": True}),),
            ),
            _node("Feedback", ("Entry",), output_schema="feedback.schema.yaml"),
            _node("Required", ("Feedback",)),
            _node("Optional", ({"from": "Feedback", "required": False},)),
            _node("Final", ("Feedback",), kind="reducer"),
        ]
    )

    def consume(snapshot, *_):
        assert snapshot["Feedback"].valid
        return snapshot["Feedback"].response

    result = _engine(
        {
            "Entry": lambda *_: "entry",
            "Feedback": lambda *_: response,
            "Required": consume,
            "Optional": consume,
            "Final": consume,
        },
        monkeypatch,
    ).run(config, {})
    assert not result.complete and not result.budget_hit
    assert [(e.passes, e.reason) for e in result.loop_exits] == [(1, "feedback_unavailable")]
    assert result.execution_order == ["Entry", "Feedback", "Required", "Optional", "Final"]
    assert result.steps == 5
    assert {key: (outcome.valid, outcome.response) for key, outcome in result.results.items()} == {
        "Entry": (True, "entry"),
        "Feedback": (True, response),
        "Required": (True, response),
        "Optional": (True, response),
        "Final": (True, response),
    }


@pytest.mark.parametrize(
    "response",
    [
        "{}",
        '{"pass": 1}',
        '{"needs_revision": false}',
        '{"needs_revision": "true"}',
        '{"needs_revision": null}',
        '{"needs_revision": []}',
    ],
)
def test_conditional_feedback_object_with_unmet_predicate_stops_normally(monkeypatch, response):
    config = _configuration(
        [
            _node(
                "Entry",
                (_feedback("Feedback", when={"field": "needs_revision", "equals": True}),),
            ),
            _node("Feedback", ("Entry",), output_schema="feedback.schema.yaml"),
            _node("Final", ("Feedback",), kind="reducer"),
        ]
    )
    result = _engine(
        {
            "Entry": lambda *_: "entry",
            "Feedback": lambda *_: response,
            "Final": lambda snapshot, *_: snapshot["Feedback"].response,
        },
        monkeypatch,
    ).run(config, {})
    assert result.complete and not result.budget_hit
    assert [(e.passes, e.reason) for e in result.loop_exits] == [(1, "condition_false")]
    assert result.execution_order == ["Entry", "Feedback", "Final"]
    assert result.steps == 3
    assert result.results["Feedback"].valid
    assert result.results["Feedback"].response == response
    assert result.results["Final"].valid
    assert result.results["Final"].response == response


@pytest.mark.parametrize("response", ["not json", "[]", "null"])
def test_fixed_count_feedback_preserves_raw_text(monkeypatch, response):
    config = _configuration(
        [
            _node("Entry", (_feedback("Feedback", 3),)),
            _node("Feedback", ("Entry",), output_schema="feedback.schema.yaml"),
            _node("Final", ("Feedback",), kind="reducer"),
        ]
    )
    seen = []

    def entry(snapshot, *_):
        seen.append(snapshot["Feedback"].response if "Feedback" in snapshot else None)
        return "entry"

    result = _engine(
        {
            "Entry": entry,
            "Feedback": lambda *_: response,
            "Final": lambda snapshot, *_: snapshot["Feedback"].response,
        },
        monkeypatch,
    ).run(config, {})
    assert result.complete and not result.budget_hit
    assert [(e.passes, e.reason) for e in result.loop_exits] == [(3, "iteration_limit")]
    assert seen == [None, response, response]
    assert Counter(a.node_key for a in result.activations) == {
        "Entry": 3,
        "Feedback": 3,
        "Final": 1,
    }
    assert result.results["Feedback"].valid
    assert result.results["Feedback"].response == response
    assert result.results["Final"].valid
    assert result.results["Final"].response == response


@pytest.mark.parametrize("failure", ["invalid", "missing", "empty", "whitespace"])
def test_unavailable_feedback_is_explicit_incomplete_but_downstream_degrades(monkeypatch, failure):
    deps = (
        ({"from": "Entry", "when": {"field": "active", "equals": True}},)
        if failure == "missing"
        else ("Entry",)
    )
    config = _configuration(
        [
            _node("Entry", (_feedback("Feedback"),)),
            _node("Feedback", deps),
            _node("Required", ("Feedback",)),
            _node("Tolerant", ("Feedback",), kind="reducer"),
            _node("Optional", ({"from": "Feedback", "required": False},)),
        ]
    )

    def feedback(*_):
        if failure == "invalid":
            raise ValueError("synthetic failure")
        return " \n " if failure == "whitespace" else ""

    functions = {
        "Entry": lambda *_: '{"active": false}',
        "Feedback": feedback,
        "Required": lambda *_: '"must not run with invalid input"',
        "Tolerant": lambda *_: '"survived"',
        "Optional": lambda *_: '"optional"',
    }
    result = _engine(functions, monkeypatch).run(config, {})
    assert not result.complete and result.terminated_within_budget
    assert [(e.passes, e.reason) for e in result.loop_exits] == [(1, "feedback_unavailable")]
    assert result.results["Tolerant"].valid
    assert result.results["Tolerant"].response == '"survived"'
    assert result.results["Optional"].valid
    if failure not in {
        "empty",
        "whitespace",
    }:  # Valid empty data retains normal forward input semantics.
        assert not result.results["Required"].valid
        assert result.results["Required"].gate == "deterministic-degraded-input"
    assert result.steps == (4 if failure == "missing" else 5)


def test_invalid_final_feedback_cannot_fall_back_to_prior_valid_output(monkeypatch):
    config = _configuration(
        [
            _node("Entry", (_feedback("Feedback"),)),
            _node("Feedback", ("Entry",)),
            _node("Final", ("Feedback",), kind="reducer"),
        ]
    )
    calls = 0

    def feedback(snapshot, *_):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError("second-pass feedback is invalid")
        return snapshot["Entry"].response

    def final(snapshot, *_):
        assert not snapshot["Feedback"].valid
        assert snapshot["Feedback"].response == ""
        return '"degraded-final"'

    result = _engine(
        {
            "Entry": lambda *_: '"entry"',
            "Feedback": feedback,
            "Final": final,
        },
        monkeypatch,
    ).run(config, {})
    assert not result.complete and not result.budget_hit
    assert [a.outcome.valid for a in result.activations if a.node_key == "Feedback"] == [
        True,
        False,
    ]
    assert not result.results["Feedback"].valid
    assert result.results["Feedback"].gate == "deterministic-error"
    assert result.results["Final"].response == '"degraded-final"'
    assert [(exit.passes, exit.reason) for exit in result.loop_exits] == [
        (2, "feedback_unavailable")
    ]


@pytest.mark.parametrize(
    ("limit", "complete", "keys", "passes"),
    [
        (4, True, {"Entry", "Feedback"}, 2),
        (3, False, set(), 1),
        (1, False, set(), 0),
    ],
)
def test_global_exact_fit_vs_cutoff_hides_unfinished_region(
    monkeypatch, limit, complete, keys, passes
):
    config = _configuration(
        [
            _node("Entry", (_feedback("Feedback", 2),)),
            _node("Feedback", ("Entry",)),
        ],
        max_steps=limit,
    )
    result = _engine(
        {
            "Entry": lambda snapshot, *_: json.dumps(
                {"pass": _body(snapshot, "Feedback")["pass"] + 1 if "Feedback" in snapshot else 1}
            ),
            "Feedback": lambda snapshot, *_: snapshot["Entry"].response,
        },
        monkeypatch,
    ).run(config, {})
    assert result.steps == limit
    assert result.complete is complete
    assert result.budget_hit is not complete
    assert set(result.results) == keys
    assert [(e.passes, e.reason) for e in result.loop_exits] == [
        (passes, "iteration_limit" if complete else "max_steps")
    ]


@pytest.mark.parametrize("executor", ["dag", "cyclic"])
@pytest.mark.parametrize(
    ("max_steps", "expected_steps", "complete"),
    [
        (None, 6, True),
        (6, 6, True),
        (5, 5, False),
        (4, 1, False),
    ],
)
def test_map_admission_counts_items_and_aggregate_atomically(
    monkeypatch, executor, max_steps, expected_steps, complete
):
    config = _configuration(
        [
            _node("Source", kind="source"),
            _node("Map", ("Source",), kind="map", fan_out={"over": "Source.items"}),
            _node("Final", ("Map",)),
        ],
        executor=executor,
        **({"max_steps": max_steps} if max_steps else {}),
    )
    calls = []
    original = nodes.NODE_HANDLERS["map"]

    def mapped(*args):
        calls.append("map")
        return original.run(*args)

    monkeypatch.setitem(nodes.NODE_HANDLERS, "map", replace(original, run=mapped))
    result = _engine({"Final": lambda snapshot, *_: snapshot["Map"].response}, monkeypatch).run(
        config, {"Source": '{"items": ["a", "b", "c"]}'}
    )
    assert result.steps == expected_steps
    assert result.complete is complete and result.budget_hit is not complete
    assert calls == ([] if max_steps == 4 else ["map"])
    mapped_activations = [a for a in result.activations if a.node_key == "Map"]
    assert [a.outcome.response for a in mapped_activations] == (
        [] if max_steps == 4 else ["a", "b", "c", '["a", "b", "c"]']
    )
    if complete:
        assert result.results["Final"].response == '["a", "b", "c"]'


@pytest.mark.parametrize("executor", ["dag", "cyclic"])
@pytest.mark.parametrize(
    ("payload", "valid", "response", "gate"),
    [
        ('{"items": []}', True, "[]", None),
        ('{"items": "not a list"}', False, "", "map-invalid-source"),
        ("not json", False, "", "map-invalid-source"),
    ],
)
def test_map_empty_and_invalid_cardinality_consume_only_aggregate(
    executor, payload, valid, response, gate
):
    config = _configuration(
        [
            _node("Source", kind="source"),
            _node("Map", ("Source",), kind="map", fan_out={"over": "Source.items"}),
        ],
        executor=executor,
        max_steps=2,
    )
    result = Engine("mock").run(config, {"Source": payload})
    assert result.steps == 2 and not result.budget_hit
    assert (
        result.results["Map"].valid,
        result.results["Map"].response,
        result.results["Map"].gate,
    ) == (
        valid,
        response,
        gate,
    )
    assert [(a.step_index, a.item_index) for a in result.activations if a.node_key == "Map"] == [
        (0, None)
    ]


def test_repeating_map_has_monotonic_indices_and_distinct_pass_identity(monkeypatch):
    config = _configuration(
        [
            _node("Entry", (_feedback("Feedback", 2),)),
            _node("Map", ("Entry",), kind="map", fan_out={"over": "Entry.items"}),
            _node("Feedback", ("Entry", "Map")),
        ],
        max_steps=10,
    )
    result = _engine(
        {
            "Entry": lambda snapshot, *_: json.dumps(
                {
                    "items": [1, 2],
                    "pass": _body(snapshot, "Feedback")["pass"] + 1
                    if "Feedback" in snapshot
                    else 1,
                }
            ),
            "Feedback": lambda snapshot, *_: snapshot["Entry"].response,
        },
        monkeypatch,
    ).run(config, {})
    assert result.complete and result.steps == 10
    assert [
        (a.step_index, a.pass_index, a.item_index)
        for a in result.activations
        if a.node_key == "Map"
    ] == [
        (0, 1, 0),
        (1, 1, 1),
        (2, 1, None),
        (3, 2, 0),
        (4, 2, 1),
        (5, 2, None),
    ]
    assert result.results["Map"].response == "[1, 2]"


@pytest.mark.parametrize(
    "change",
    [
        "unmarked",
        "nonloop",
        "nested",
        "overlap",
        "missing_bound",
        "bool_bound",
        "nonrunnable_producer",
        "nonrunnable_entry",
        "budget",
        "forward_bound",
        "dag_bound",
    ],
)
def test_programmatic_topology_rejected_before_backend_opens(change):
    config = _configuration(
        [
            _node("Entry", (_feedback("Feedback"),)),
            _node("Feedback", ("Entry",)),
        ]
    )
    entry, feedback = config.entries
    executor = "cyclic"
    if change == "unmarked":
        entry = replace(entry, edges=(Edge("Feedback"),))
    elif change == "nonloop":
        feedback = replace(feedback, edges=())
    elif change in {"nested", "overlap"}:
        feedback = replace(
            feedback, edges=(*feedback.edges, Edge("Feedback", backward=True, max_iterations=2))
        )
    elif change == "missing_bound":
        entry = replace(entry, edges=(Edge("Feedback", backward=True),))
    elif change == "bool_bound":
        entry = replace(entry, edges=(Edge("Feedback", backward=True, max_iterations=True),))
    elif change == "nonrunnable_producer":
        feedback = replace(feedback, non_graph_infra=True)
    elif change == "nonrunnable_entry":
        entry = replace(entry, non_graph_infra=True)
    elif change == "budget":
        entry = replace(entry, edges=(Edge("Feedback", backward=True, budget=2, max_iterations=3),))
    elif change == "forward_bound":
        feedback = replace(feedback, edges=(Edge("Entry", max_iterations=3),))
    elif change == "dag_bound":
        executor = "dag"
    config = replace(
        config,
        entries=(entry, feedback),
        by_key={e.key: e for e in (entry, feedback)},
        executor=executor,
    )
    opened = []

    @contextmanager
    def provider(_):
        opened.append(True)
        yield None

    with pytest.raises(ValueError):
        Engine(provider).run(config, {})
    assert opened == []


@pytest.mark.parametrize("shape", ["nested", "overlapping"])
def test_distinct_unsupported_region_shapes_rejected_with_guidance(shape):
    if shape == "nested":
        records = [
            _node("A", (_feedback("D"),)),
            _node("B", ("A", _feedback("C", 2))),
            _node("C", ("B",)),
            _node("D", ("C",)),
        ]
    else:
        records = [
            _node("A", (_feedback("C"),)),
            _node("B", ("A", _feedback("D", 2))),
            _node("C", ("B",)),
            _node("D", ("B",)),
        ]
    config = _configuration(records)

    @contextmanager
    def provider(_):
        raise AssertionError("topology must fail before backend acquisition")
        yield  # pragma: no cover

    with pytest.raises(ValueError, match=r"overlapping/nested.*exactly one feedback edge"):
        Engine(provider).run(config, {})


@pytest.mark.parametrize("limit", [None, 0, -1, True, 1.0, 1.5, "3"])
def test_loader_rejects_missing_or_invalid_total_pass_bounds(limit):
    edge = _feedback("Entry", limit)
    if limit is None:
        del edge["max_iterations"]
    with pytest.raises(ValueError, match="max_iterations"):
        _configuration([_node("Entry", (edge,))])


@pytest.mark.parametrize(
    "edge,executor,message",
    [
        (_feedback("Entry", budget=2), "cyclic", "legacy budget"),
        (_feedback("Entry"), "dag", "requires executor: cyclic"),
        ({"from": "Entry", "max_iterations": 3}, "cyclic", "requires backward"),
    ],
)
def test_loader_rejects_conflicting_or_inert_loop_grammar(edge, executor, message):
    with pytest.raises(ValueError, match=message):
        _configuration([_node("Entry", (edge,))], executor=executor)


def test_loop_roundtrip_fingerprint_and_forward_sink():
    document = yaml.safe_load((FIXTURE / "agent_graph.yaml").read_text())
    first = Configuration.from_document(document, root=FIXTURE)
    serialized = [entry_to_dict(e) for e in first.entries]
    assert (
        Configuration.from_document({**document, "agents": serialized}, root=FIXTURE).entries
        == first.entries
    )
    assert serialized[1]["edges"][1] == {
        "from": "Challenger",
        "required": True,
        "backward": True,
        "max_iterations": 3,
        "when": {"field": "needs_revision", "equals": True},
    }
    document["agents"][1]["edges"][1]["max_iterations"] = 4
    assert Configuration.from_document(document, root=FIXTURE).fingerprint != first.fingerprint
    loop_only = first.entries[1:3]
    assert get_executor("cyclic").sinks(loop_only) == ["Challenger"]
