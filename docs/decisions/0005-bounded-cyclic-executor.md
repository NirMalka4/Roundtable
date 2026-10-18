# ADR 0005: Bounded, disjoint cyclic regions

**Status:** Accepted (2026-10-18)

Keep DAG as the default executor. Add an opt-in `cyclic` executor behind the
existing executor registry, reusing `NODE_HANDLERS`, validated output submission,
predicates, input builders, and activation history. No new runtime dependency.

An incoming feedback edge identifies its producer, entry, total-pass bound, and
optional repeat predicate. Derive region membership from topology: each cyclic
strongly connected component has exactly one marked feedback edge and an acyclic
forward body. Support self-loops, branches/joins, and disjoint sequential or
parallel regions. Reject unmarked cycles, non-loop feedback, non-runnable
endpoints, nested/overlapping regions, and competing feedback edges.

The cyclic coordinator uses stable ready waves and one bounded worker pool.
External inputs freeze at region start; outside consumers wait for whole-region
finalization. Each pass clears local readiness, skipped state, and outputs.
Only the declared previous-pass feedback reaches the next entry. A fresh node
invocation starts a fresh backend session; intra-invocation retries are unchanged.

`max_iterations` counts total passes, including the first. The legacy `budget`
means additional activations and remains DAG-inert; cyclic rejects it rather than
reinterpreting it. A false repeat predicate and the iteration limit are normal
exits, not convergence claims. Unavailable feedback finalizes the current pass
for normal downstream degradation but explicitly makes the run incomplete.
Global activation-budget exhaustion is a separate incomplete exit and does not
publish unfinished region outputs.

Both executors count actual activations, including map items plus the aggregate.
Reserve each map expansion atomically using the same cardinality resolution as
execution; never drop data to fit a budget.

Final results remain final per-node outcomes, not cost-accumulated replacements.
Explicit finalization/skipped metadata prevents older passes from resurfacing.
Persist retained activation history, separate pass/item identity, exit facts,
and all-activation accounting, preserving historical artifact readers.

**Alternatives:** extending the default DAG scheduler would risk its asynchronous
readiness contract. A LangGraph adapter would still need region barriers,
Roundtable input/output mapping, pass bounds, and artifact/retention integration,
while adding a dependency and a larger migration surface. Revisit that option
before adding unrestricted routing, child workflows, checkpointing, or resume.
Those features and nested loops are not part of this decision.
