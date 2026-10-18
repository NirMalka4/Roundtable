# Bounded cyclic workflows

Use the default DAG executor for one-pass workflows. Select `executor: cyclic`
when a bounded region must revise its work. The accepted document shape remains
[`config_meta.schema.yaml`](../roundtable/graph/config_meta.schema.yaml);
[ADR 0005](decisions/0005-bounded-cyclic-executor.md) explains the boundary.

The complete, offline-only
[cyclic fixture](../tests/fixtures/cyclic_workflow/agent_graph.yaml) contains a
source, deterministic Reviewer and Challenger, a feedback schema, plugin
functions, and one final Summary. From the repository root:

```text
python -m roundtable.cli doctor --static --config tests/fixtures/cyclic_workflow
```

Run it without a production provider:

```python
import json
from roundtable.engine import Engine
from roundtable.graph import Configuration

configuration = Configuration.from_file("tests/fixtures/cyclic_workflow")
run = Engine("mock").run(configuration, {"Source": "synthetic input"})
assert run.complete
assert json.loads(run.results["Summary"].response) == {
    "draft": "revision-2", "passes": 2,
}
assert run.loop_exits[0].reason == "condition_false"
```

This is a test/example bundle, not a shipped review configuration. Its Python
plugin import is repository-relative; when moving the bundle, move the plugin
and update its declared import path too.

## Feedback and passes

In the fixture, Reviewer declares an incoming feedback dependency **from
Challenger**. `from` always names the producer; it never reverses meaning.
`backward: true` makes that value previous-pass feedback rather than a first-pass
prerequisite. No unavailable-feedback placeholder is injected on pass one.
The engine derives the repeated region from the graph, without member lists or
named loop policies.

The fixture's bound allows **three total passes**, including the first.
After a completed pass, its predicate requests another pass while
`needs_revision` is true. The deterministic Challenger changes it to false on
pass two, so Summary receives revision two. Remove `when` from that feedback
edge for fixed-count repetition; a bound of one still executes the first pass.

Both generic and review input builders deliver the previous-pass value, as do
deterministic handlers. Each invocation gets a fresh backend session; retries
within an invocation retain their existing session behavior.

## Timing, failures, and budgets

- Sources and other outside nodes execute once. External inputs freeze when the
  region starts. A consumer of **any** region member waits for the entire region
  to finish, even if that producer runs early in each pass.
- Every new pass resets region-local readiness, outputs, and skips. A branch
  skipped or invalid in the final pass cannot contribute an older valid output.
- `condition_false` and `iteration_limit` are normal exits. The latter is a
  bound, not a claim of convergence; downstream reads the latest final pass.
- Missing, empty, or invalid feedback records `feedback_unavailable` and makes
  the run incomplete. Downstream still executes under the ordinary
  required/optional input and tolerant-reducer rules.
- The separate global `max_steps` counts **all activation records**, including
  map items and the aggregate, in either executor. An expansion either fits
  completely or does not launch. Exact fit is not truncation.
- Global cutoff records `budgetHit` and unfinished regions exit with
  `max_steps`; their provisional outcomes remain in audit history, not results.

`run.results` contains only final logical node outcomes. `run.activations`
retains every execution; `step_index` increases per node, `pass_index` is the
one-based loop pass, and `item_index` is the separate zero-based map item.
Persisted traces retain this projected history and exit facts. Usage accounting
includes every real activation exactly once; final output sections remain unique.

## Supported topology and migration

Self-loops, branches/joins inside a region, and disjoint sequential or parallel
regions are supported. One bounded worker pool serves the entire cyclic run;
ready waves commit in declaration order. DAG retains its asynchronous readiness.
Sink discovery ignores feedback and uses the forward graph; existing
`sink_cardinality` checks still apply (a loop-only graph exposes its forward sink).

Nested or overlapping regions, multiple feedback edges in one cyclic component,
unmarked cycles, non-loop feedback, and non-runnable feedback endpoints are
rejected by static doctor and before backend acquisition in `Engine.run`.
Legacy `budget` remains inert under DAG and means additional activations.
Cyclic rejects it with migration guidance: choose a total-pass `max_iterations`
explicitly rather than copying the old number. DAG rejects active total-pass
declarations. Shipped review bundles stay on DAG.
