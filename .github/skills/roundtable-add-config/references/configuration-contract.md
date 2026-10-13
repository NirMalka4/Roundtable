# Configuration bundle contract

Validated against `roundtable/graph/model.py`, `roundtable/graph/loader.py`,
`roundtable/engine/agent_runner/run_loop.py`, `roundtable/backend/mock_runner.py`, and
`roundtable/graph/config_meta.schema.yaml` on 2026-10-11. Re-check by loading representative
documents, running `roundtable doctor --static`, and executing the focused graph/backend tests.

A bundle root contains one `agent_graph.yaml` plus only the prompt, schema, gate, hint, and plugin
files that document references. `Configuration.from_document(document, root=...)` validates the
same document shape that `Configuration.from_file(root)` loads.

Generic configurations need no review vocabulary or `enums.yaml`. When a run feature needs ordered
domain values, declare optional `domain_values` in `agent_graph.yaml`: point `schema` at an existing
vocabulary under `schemas/`, or use inline `values` only when no schema already owns them. The
resolved typed values belong to that `Configuration` and are included in its fingerprint and
session identity.

Begin with one source and one consumer. Explicitly choose the executor, sink cardinality, and
publishing behavior. `publisher` is canonical; `sink` remains a compatibility alias and a document
cannot declare both. A null publisher means no publishing adapter. Add a projector or report only
when the domain result requires one. When publishing uses severity filtering, declare
`publishing.default_min_severity` from that configuration's `domain_values.severity`; null or
absence publishes all severities by default. Add plugins only for behavior unavailable in
graph/schema/gates.

Every external input is passed under its source-node key:

```python
from roundtable.engine import Engine
from roundtable.graph import Configuration

configuration = Configuration.from_file(bundle_root)
run = Engine("mock").run(configuration, {source_key: source_payload})
```

The mock backend registers configuration plugins, exercises scheduling and prompt composition,
submits schema examples through the structured-output path, applies simulation transforms and
gates, forwards schema-less backend text unchanged, and assembles the terminal result without
tokens or live I/O. Assert the actual terminal response and validity; “did not throw” is not a
smoke criterion.

`roundtable doctor --static` is deterministic and does not authenticate to resolve current
model/tool capabilities. Default doctor performs live capability preflight; use it only when the
task requires current support evidence. Unsupported model/reasoning-effort pairs fail that live
preflight. Absence of `reasoning_effort` delegates the choice to the runtime.

`timeout_seconds` is a hard deadline for one backend turn. Runtime failure, including timeout, is
terminal. Only structured-output rejection or omission can start another turn, normally by
resuming the retained session.

Frozen replay must restore the recorded repository and provider-visible context or fail. A replay
that cannot restore those inputs is not an acceptable payload-only substitute.
