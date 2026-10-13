# Agent admission and qualification

Read this before deciding to add a node. A persona or model assignment is not an admission reason.

## Admission rubric

Answer every row with repository/config evidence:

| Dimension | Required answer |
| --- | --- |
| Objective | Which distinct decision, defect class, or transformation does the node own? |
| Proof | Which falsifiable proof obligation distinguishes success from plausible prose? |
| Evidence | Which inspectable source types can satisfy the proof, and how is provenance carried downstream? |
| Consumer | Which exact fields and behavior does the next node/projector consume? |
| Independence | What can this node discover that existing nodes cannot obtain through the same prompt, context, and tool path? |
| Tools | Which least-privilege tools/MCP servers are required by the evidence need? |
| Contract | Is structured output required by a real consumer, and which deterministic invariants can gates enforce? |
| Operations | Which model/effort/timeout hypothesis is being tested, what failures are terminal, and what degradation is acceptable? |
| Qualification | Which exact frozen cases, baseline, unique findings, budgets, and promotion/rollback criteria apply? |

Reject the node, merge it into an existing node, or implement a deterministic handler when a core
row has no grounded answer.

## Design implications

- Distinct prompt personas are weak evidence. Distinct objectives, proof forms, evidence sources,
  tools, context, and downstream decisions are stronger independence mechanisms.
- Let discovery happen independently before cross-agent influence when the goal is uncorrelated
  evidence. Use deterministic consolidation and explicit adjudication rather than free-form debate.
- Select models and reasoning effort by measured role fit, reliability, and cost. A generally
  stronger or newer model is not automatically a better specialist.
- A team can retain recall while losing independent corroboration. Measure unique true positives
  and reviewer overlap, not only the final verdict.

## Worked example: proof-based review roles

The Buddies reviewers are differentiated by proof, not labels:

- Big-O derives current and proposed work models and establishes execution relevance.
- Counter Case supplies a located contract, concrete input, complete trace, reachable caller, and
  defeated counter-case.
- Taint Check establishes attacker-controlled reachability from entry point to unguarded sink.
- Red-Green separates executed test evidence from static inference.
- North Star evaluates structural boundaries, ownership, reversibility, and source-of-truth.
- Smell Check requires a concrete maintainability symptom and a better construct worth its blast
  radius.

Discovery, adjudication, and remediation qualification are separate contracts: discovery proposes
proved concerns; adjudication covers and decides the supplied corpus; remediation qualification
determines whether a safe, evidence-backed proposal can be published. The example is useful because
the proof obligations and consumers differ, not because the roles have distinct names.

## Qualification protocol

1. Freeze exact source/base inputs and preregister known-positive and known-negative expectations.
2. Keep downstream adjudication fixed when isolating one discovery-node change.
3. Compare against the current reliable role baseline and record configuration fingerprints.
4. Require valid completion, expected unique evidence, acceptable false-positive burden, and
   declared latency/token/credit budgets.
5. Replicate before changing a production default. One success is one observation.
6. Define rollback before promotion.

Use deterministic mock/static doctor for ordinary wiring changes. Production model/effort or
multi-agent behavior changes require comparative qualification, but no live evaluation may launch
without explicit user approval after deterministic validation is complete.

## Evidence provenance

Validated 2026-10-11 against the Buddies graph/schemas, the graph meta-schema, runtime capability
validation, the agent run loop, and frozen qualification artifacts. Those qualifications showed
that role fit, reliability, corroboration, and cost can change independently; exact model
assignments were intentionally not retained as generic guidance. Re-check the sources when the graph
contract, backend model surface, timeout behavior, or evaluation tooling changes.
