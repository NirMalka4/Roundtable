"""Stable ready-wave coordinator for disjoint, bounded cyclic regions."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

from roundtable.backend import Backend
from roundtable.graph import Configuration, GraphEntry, evaluate_predicate
from roundtable.settings import DEFAULT_CONCURRENCY, DEFAULT_MAX_ATTEMPTS

from .agent_runner import AgentRunOutcome
from .dag_scheduler import _parse_output
from .inputs import AgentInputBuilder, default_agent_input, effective_entry
from .model import Activation, LoopExit, RunResult, _runnable_graph_entries
from .nodes import NodeContext, activation_footprint, dispatch_node
from .topology import LoopRegion, analyze_topology


@dataclass
class _Unit:
    members: tuple[str, ...]
    loop: LoopRegion | None
    external: dict[str, AgentRunOutcome]
    pass_index: int = 1
    results: dict[str, AgentRunOutcome] = field(default_factory=dict)
    terminal: set[str] = field(default_factory=set)
    skipped: set[str] = field(default_factory=set)
    feedback: AgentRunOutcome | None = None

    def snapshot(self, key: str) -> dict[str, AgentRunOutcome]:
        snapshot = {**self.external, **self.results}
        if self.loop and key == self.loop.entry and self.feedback is not None:
            snapshot[self.loop.feedback.source] = self.feedback
        return snapshot


def _repeat_reason(unit: _Unit) -> str | None:
    loop = unit.loop
    assert loop is not None
    outcome = unit.results.get(loop.feedback.source)
    if outcome is None or not outcome.valid or not outcome.response.strip():
        return "feedback_unavailable"
    if loop.feedback.when is not None:
        try:
            output = json.loads(outcome.response)
        except json.JSONDecodeError:
            return "feedback_unavailable"
        if not isinstance(output, Mapping):
            return "feedback_unavailable"
        if not evaluate_predicate(loop.feedback.when, output):
            return "condition_false"
    assert loop.feedback.max_iterations is not None
    if unit.pass_index >= loop.feedback.max_iterations:
        return "iteration_limit"
    return None


def _next_pass(unit: _Unit) -> None:
    assert unit.loop is not None
    unit.feedback = unit.results[unit.loop.feedback.source]
    unit.pass_index += 1
    unit.results.clear()
    unit.terminal.clear()
    unit.skipped.clear()


def run_graph_cyclic(
    *,
    backend: Backend,
    configuration: Configuration,
    entries: list[GraphEntry] | None = None,
    concurrency: int = DEFAULT_CONCURRENCY,
    add_dirs: list[str] | None = None,
    agent_input_builder: AgentInputBuilder = default_agent_input,
    source_payloads: Mapping[str, str] | None = None,
    session_reuse: bool = True,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    cwd: str | None = None,
    max_steps: int | None = None,
) -> RunResult:
    entries = entries if entries is not None else _runnable_graph_entries(configuration)
    topology = analyze_topology(entries)
    by_key = {entry.key: entry for entry in entries}
    owners = {key: members[0] for members in topology.units for key in members}
    scheduled = frozenset(by_key)
    ctx = NodeContext(
        backend,
        configuration,
        add_dirs,
        cwd,
        source_payloads or {},
        session_reuse,
        max_attempts,
        {},
        scheduled,
        agent_input_builder,
    )
    result = RunResult([], [], max_steps=max_steps, finalized_keys=frozenset())
    published: dict[str, AgentRunOutcome] = {}
    finalized: set[str] = set()
    skipped: set[str] = set()
    done: set[str] = set()
    active: dict[str, _Unit] = {}
    indices: Counter[str] = Counter()
    admitted = 0

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        while len(done) < len(topology.units):
            for members in topology.units:
                owner = members[0]
                if (
                    owner not in done
                    and owner not in active
                    and topology.dependencies[owner] <= done
                ):
                    active[owner] = _Unit(members, topology.loops.get(owner), dict(published))
            ready = []
            for entry in entries:
                unit = active.get(owners[entry.key])
                if unit is None or entry.key in unit.terminal:
                    continue
                local_deps = set(entry.dep_keys) & set(unit.members)
                if not local_deps <= unit.terminal:
                    continue
                snapshot = unit.snapshot(entry.key)
                if any(
                    edge.when is not None
                    and not evaluate_predicate(edge.when, _parse_output(snapshot.get(edge.source)))
                    for edge in entry.forward_edges
                ):
                    unit.terminal.add(entry.key)
                    unit.skipped.add(entry.key)
                    continue
                effective = effective_entry(entry, feedback_available=unit.pass_index > 1)
                degraded = tuple(
                    key
                    for key in effective.required_dep_keys
                    if key in scheduled and (key not in snapshot or not snapshot[key].valid)
                )
                footprint = activation_footprint(effective, snapshot)
                if max_steps is not None and admitted + footprint > max_steps:
                    result.budget_hit = True
                    break
                admitted += footprint
                effective_by_key = {**configuration.by_key, entry.key: effective}
                invocation_ctx = replace(
                    ctx, configuration=replace(configuration, by_key=effective_by_key)
                )
                ready.append(
                    (
                        unit,
                        entry.key,
                        pool.submit(dispatch_node, effective, snapshot, degraded, invocation_ctx),
                    )
                )
            for unit, key, future in ready:
                _, outcome, meta = future.result()
                unit.results[key] = outcome
                unit.terminal.add(key)
                if key not in result.execution_order:
                    result.execution_order.append(key)
                subs = meta.get("fan_out_activations", [])
                for item_index, sub in enumerate([*subs, outcome]):
                    result.activations.append(
                        Activation(
                            key,
                            indices[key],
                            sub,
                            unit.pass_index if unit.loop else None,
                            item_index if item_index < len(subs) else None,
                        )
                    )
                    indices[key] += 1
            for owner, unit in list(active.items()):
                if len(unit.terminal) != len(unit.members):
                    continue
                if unit.loop:
                    reason = _repeat_reason(unit)
                    if reason is None:
                        if not result.budget_hit:
                            _next_pass(unit)
                        continue
                    result.loop_exits.append(
                        LoopExit(unit.loop.entry, unit.members, unit.pass_index, reason)
                    )
                published.update(unit.results)
                finalized.update(unit.results)
                skipped.update(unit.skipped)
                done.add(owner)
                del active[owner]
            if result.budget_hit:
                for unit in active.values():
                    if unit.loop:
                        completed_passes = unit.pass_index - (
                            len(unit.terminal) < len(unit.members)
                        )
                        result.loop_exits.append(
                            LoopExit(unit.loop.entry, unit.members, completed_passes, "max_steps")
                        )
                break
    result.finalized_keys = frozenset(finalized)
    result.skipped_keys = frozenset(skipped)
    return result
