---
name: roundtable-add-config
description: Create a complete Roundtable configuration bundle or compose a new graph configuration for explicit programmatic Engine use, including scaffolding, validation, doctor, and mock execution. Use for requests such as "create a new Roundtable configuration". Do NOT use to add one node to an existing bundle (roundtable-add-agent), change settings, run a review (inspectorx-review), author standalone custom agents (agent-forge), or make MCP-only changes (roundtable-manage-mcp).
---

# Add a Roundtable configuration

Create one document accepted by `Configuration.from_document` and one explicit execution path
through `Engine.run(configuration, inputs)`.

## References

| File | Read when |
| --- | --- |
| `references/team-design-and-evaluation.md` | Required before choosing topology, roles, models, or verification depth. |
| `references/configuration-contract.md` | Before designing topology, files, or execution. |
| `references/scaffold-spec.md` | Before invoking the scaffolder. |

## Script

Run [`scripts/scaffold_config.py`](scripts/scaffold_config.py):

```bash
python scripts/scaffold_config.py --spec <spec.json> [--write]
```

Preview is the default. `--write` refuses overwrite, writes atomically, runs doctor, and removes only
files it created when doctor fails. The script never chooses a model, fields, gates, node kind, or
publishing behavior.

## Workflow

1. Establish whether the configuration serves the review CLI or direct `Engine` use. Define the
   external inputs, one observable domain result, and whether projection, reporting, or publishing
   is required.
2. Start with the minimum topology. Complete the role-admission table for every additional node;
   reject persona-only duplication. Predeclare the verification tier and success criteria before
   choosing models or running comparisons.
3. Start with one source, one consumer, `executor: dag`, canonical `publisher`, and explicit
   `sink_cardinality`. Add projectors, reports, publishers, or plugins only when the result contract
   requires them. `sink` is a compatibility alias, not the preferred authoring term.
4. Write the explicit scaffold spec. Preview it, inspect every generated path and graph value, then
   use `--write`.
5. Add each LLM node through `roundtable-add-agent`.
6. Load the result with `Configuration.from_file`; run deterministic
   `roundtable doctor --static --config <bundle>`. Run default authenticated doctor only when the
   task requires evidence that declared models and tools are currently supported.
7. Execute a deterministic mock assertion:

   ```python
   configuration = Configuration.from_file(bundle)
   result = Engine("mock").run(configuration, {source_key: source_value})
   assert result.results[result_key].valid
   assert result.results[result_key].response == expected_response
   ```

8. Run focused tests and `python scripts/gates.py`. For production topology or model-profile
   changes, run the predeclared comparative qualification only after deterministic validation and
   explicit user approval.

## Hard rules

- Do not create a parallel bundle model or `AgentSpec`; use `Configuration`.
- Do not teach `ROUNDTABLE_CONFIG_ROOT` as the authoring boundary; pass roots and configurations
  explicitly.
- Add plugins only for domain behavior that graph/schema/gates cannot express.
- Do not add a node because its persona, model name, or nominal expertise differs. Require a
  distinct objective, proof obligation, evidence channel, tool/context need, or downstream
  decision.
- Do not use free-form agent conversation where a declared state transition and typed or
  deterministic contract can express the workflow.
- Do not create `enums.yaml` or impose review terms on a generic graph. Add optional
  `domain_values` only for an invoked run feature that needs ordered values, reusing an existing
  schema vocabulary when available.
- When severity-filtered publishing needs a default floor, declare
  `publishing.default_min_severity` from that configuration's severity values; do not infer one
  from a conventional label or rank position.
- If source inputs or the final domain result are unknown, ask before scaffolding.
