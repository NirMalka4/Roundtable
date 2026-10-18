"""Pure structured-loop analysis shared by execution, validation and sink discovery."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from roundtable.graph import Edge, GraphEntry, find_dep_cycle

from .nodes import NODE_HANDLERS


@dataclass(frozen=True)
class LoopRegion:
    members: tuple[str, ...]
    entry: str
    feedback: Edge


@dataclass(frozen=True)
class Topology:
    units: tuple[tuple[str, ...], ...]
    loops: dict[str, LoopRegion]
    dependencies: dict[str, frozenset[str]]
    sinks: tuple[str, ...]


def analyze_topology(entries: Sequence[GraphEntry]) -> Topology:
    runnable = {
        entry.key for entry in entries if entry.kind in NODE_HANDLERS and not entry.non_graph_infra
    }
    for entry in entries:
        for edge in entry.edges:
            if edge.budget is not None:
                raise ValueError(
                    f"{entry.key}: legacy budget is not supported by cyclic; use max_iterations"
                )
            if edge.max_iterations is not None and not edge.backward:
                raise ValueError(f"{entry.key}: max_iterations requires backward: true")
            if edge.backward:
                if entry.key not in runnable or edge.source not in runnable:
                    raise ValueError(
                        f"{entry.key}: feedback endpoints must be runnable nodes ({edge.source!r})"
                    )
                if type(edge.max_iterations) is not int or edge.max_iterations < 1:
                    raise ValueError(
                        f"{entry.key}: feedback requires a positive integer max_iterations"
                    )
    entries = [entry for entry in entries if entry.key in runnable]
    by_key = {entry.key: entry for entry in entries}
    keys = set(by_key)
    cycle = find_dep_cycle(by_key, keys)
    if cycle:
        raise ValueError("unmarked forward dependency cycle: " + " -> ".join(cycle))
    adjacency = {
        entry.key: {edge.source for edge in entry.edges if edge.source in keys} for entry in entries
    }
    reachable: dict[str, set[str]] = {}
    for key in by_key:
        visited: set[str] = set()
        pending = [key]
        while pending:
            current = pending.pop()
            if current not in visited:
                visited.add(current)
                pending.extend(adjacency[current] - visited)
        reachable[key] = visited

    units: list[tuple[str, ...]] = []
    assigned: set[str] = set()
    loops: dict[str, LoopRegion] = {}
    for entry in entries:
        if entry.key in assigned:
            continue
        members = tuple(
            k for k in by_key if k in reachable[entry.key] and entry.key in reachable[k]
        )
        assigned.update(members)
        feedbacks = [(key, edge) for key in members for edge in by_key[key].edges if edge.backward]
        for key, edge in feedbacks:
            if edge.source not in members:
                raise ValueError(
                    f"{key}: feedback {edge.source!r} must close a forward path within runnable nodes"
                )
        cyclic = len(members) > 1 or entry.key in adjacency[entry.key]
        if cyclic:
            if len(feedbacks) != 1:
                raise ValueError(
                    f"overlapping/nested region {members}: exactly one feedback edge is supported"
                )
            target, feedback = feedbacks[0]
            loops[entry.key] = LoopRegion(members, target, feedback)
        elif feedbacks:
            raise ValueError(f"{entry.key}: feedback must close a forward path")
        units.append(members)
    owner = {key: unit[0] for unit in units for key in unit}
    dependencies = {
        unit[0]: frozenset(
            owner[dep]
            for key in unit
            for dep in by_key[key].dep_keys
            if dep in owner and owner[dep] != unit[0]
        )
        for unit in units
    }
    consumed = {dep for entry in entries for dep in entry.dep_keys if dep in keys}
    return Topology(tuple(units), loops, dependencies, tuple(sorted(keys - consumed)))
