# Scaffolder spec

The JSON object supplies every design choice. Required top-level values are `root`, `name`,
`executor`, `publisher`, `sink_cardinality`, `source`, and `node`. Legacy specs may supply `sink`
instead of `publisher`; supplying both is an error, and generated documents always use
`publisher`. Optional graph declarations are
`branding`, `projector`, `report`, `plugins`, `max_steps`, `domain_values`, and `publishing`. Use
`domain_values` only when a run feature needs ordered values; select either an existing schema
vocabulary or inline values as described in `configuration-contract.md`. A non-null
`publishing.default_min_severity` must name one of the declared severity values.

`source` requires `key` and `emoji`. `node` requires `key`, `kind`, `emoji`, `agent_id`, and
`display_name`. An LLM node also requires `description`, `prompt_body`, and explicit `model`.
`output_schema` may be absent or null for a schema-less node; such a node must not declare
structured-output gates. A schema-backed node supplies the complete schema with a conforming
`examples[0]` and non-empty ordered `ovg_gates` containing `json_schema`. Optional
`reasoning_effort`, `timeout_seconds`, `tools`, `tool_policy`, and `mcp` values are copied without
interpretation and validated by the current graph/runtime contracts. A code/reducer node requires
`code_fn`.

Example shape:

```json
{
  "root": "C:/tmp/example-bundle",
  "name": "example",
  "executor": "dag",
  "publisher": null,
  "sink_cardinality": "one",
  "source": {"key": "Input", "emoji": "I"},
  "node": {
    "key": "Result",
    "kind": "llm",
    "emoji": "R",
    "agent_id": "result",
    "display_name": "Result",
    "description": "Produces the requested deterministic demo result.",
    "prompt_body": "# Result\n\nUse the supplied input.",
    "model": "gpt-5.6-sol",
    "reasoning_effort": "medium",
    "timeout_seconds": 600,
    "output_schema": {
      "$schema": "https://json-schema.org/draft/2020-12/schema",
      "type": "object",
      "additionalProperties": false,
      "required": ["value"],
      "properties": {"value": {"type": "string", "description": "The domain result."}},
      "examples": [{"value": "example"}]
    },
    "ovg_gates": [{"gate": "json_schema"}],
    "tools": []
  }
}
```

Preview first. A write refuses any generated target that already exists. Plugin modules must already
exist under the target root so the scaffolder never invents plugin behavior.

The scaffolder does not recommend or infer topology, model, reasoning effort, timeout, tool access,
MCP access, or a publishing floor. Complete the admission and evaluation decisions in
`team-design-and-evaluation.md` before producing the spec.
