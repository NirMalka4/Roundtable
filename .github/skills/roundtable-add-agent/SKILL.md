---
name: roundtable-add-agent
description: >-
  Add or modify one node in an existing Roundtable configuration bundle end to end: graph entry,
  edges, prompt, output schema, OVG gates, tools/MCP bindings, optional plugin behavior, and doctor
  validation. Use for requests such as "add one reviewer to Buddies". Do NOT use for whole-bundle
  creation (roundtable-add-config), prompt-body-only work (roundtable-agent-forge), standalone
  custom agents (agent-forge), MCP server implementation (mcp-builder), registry-only MCP changes
  (roundtable-manage-mcp), or running reviews (inspectorx-review).
---

# Add or change a Roundtable agent

Change one node through the run-scoped `Configuration` architecture. Derive graph, schema, and gate
choices from the explicit target and its consumers; do not maintain a second roster or dialect.

## References

| File | Read when |
| --- | --- |
| `references/agent-admission-and-qualification.md` | Required before deciding whether a node should be added. |
| `references/output-contracts-and-gates.md` | Required before creating or changing any LLM node. |
| `references/current-architecture.md` | Before changing graph, plugin, fan-in, or execution wiring. |

## Script

Run [`scripts/inspect_bundle.py`](scripts/inspect_bundle.py):

```bash
python scripts/inspect_bundle.py --config <name-or-path> [--agent <key>] --json
```

The script emits configuration identity, topology, registered kinds, capability inventory, gates,
schemas, finding markers, and MCP bindings. It makes no edits and no recommendations.

## Workflow

1. Resolve the explicit target and load it through `Configuration.from_file`. Inspect it with the
   script before editing.
2. Complete the admission rubric: objective, proof, evidence, consumer, independence, tools,
   contract, operations, and qualification. Reject or merge persona-only duplication; prefer a
   deterministic handler for computable work.
3. Trace the task, downstream consumer, required evidence, degradation behavior, and domain result.
   Ask only when those cannot be established from code/config.
4. Select `kind` from `roundtable.engine.NODE_HANDLERS`. Use an LLM for variable judgment; use a
   registered code/reducer handler for deterministic transformation.
5. For an LLM body, invoke `roundtable-agent-forge`.
6. Define the schema from fields the downstream reader consumes. Then select deterministic gates
   whose declared `requires` paths and semantic invariant apply.
7. Add `edges` from actual data requirements. Let doctor derive finding producers, zero-drop
   consolidation coverage, cross-agent references, fan-out, and sink topology.
8. Grant the smallest tool and MCP surface supported by observed need. Delegate registry changes to
   `roundtable-manage-mcp`.
9. Register bundle Python behavior only through `roundtable.plugins`.
10. Run focused tests and deterministic `roundtable doctor --static --config <bundle>`. Use live
    doctor or role qualification only when the declared capability or production behavior requires
    it, and only after explicit user approval for live evaluation.
11. Run `python scripts/gates.py`.

## Hard rules

- `roundtable/graph/config_meta.schema.yaml` is the sole graph-field roster. Do not copy or narrow
  it into prose.
- Give an LLM node `output_schema` and ordered `ovg_gates` only when downstream consumers require
  structured output. The schema implies the reserved submission transport; a schema-less node
  returns unvalidated text and declares no structured-output gates.
- Do not admit a node because of persona, model name, or broad expertise. Require distinct proof,
  evidence, context/tool access, or a downstream decision.
- Declare runtime failure and degradation behavior. A timeout is terminal; there is no hidden fresh
  retry after runtime failure.
- Do not invent a downstream contract. Stop and ask when the actual consumer cannot establish it.
- Do not add a fan-in checker or prose kind roster; doctor and `NODE_HANDLERS` own those facts.
- Pass the configuration explicitly to runtime APIs; never teach ambient bundle selection.
