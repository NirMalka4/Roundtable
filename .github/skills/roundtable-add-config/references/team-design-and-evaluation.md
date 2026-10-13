# Team design and evaluation

Read this before choosing topology, roles, models, reasoning effort, or verification depth.

Design around independent information and verifiable state transitions. More agents are not a goal:
each node must contribute a distinct objective, proof, evidence channel, or deterministic
transformation that the existing topology does not already provide.

## Minimum topology

Begin with the smallest configuration that can produce the domain result. Prefer one capable node
until another node has a distinct, testable contribution. Do not create several nodes whose only
difference is persona wording, nominal expertise, or model name.

For every additional node, complete this table before scaffolding:

| Question | Required answer |
| --- | --- |
| Objective | Which decision, defect class, or transformation does it own? |
| Inputs | Which context is necessary and intentionally different? |
| Proof | What falsifiable proof form must it produce? |
| Evidence | Which inspectable sources can satisfy that proof? |
| Tools | Which least-privilege tools or MCP servers are required? |
| Consumer | Which downstream node/projector reads which fields? |
| Unique value | What can it add that existing nodes cannot obtain through the same path? |
| Operations | What reliability, timeout, latency, and cost hypothesis is being tested? |

Reject or merge a role when its answers do not distinguish it. Prefer a deterministic handler when
the transformation is fully computable.

## Topology rubric

- Discovery nodes work independently before cross-agent influence when independent evidence is the
  purpose of the topology.
- Consolidation is deterministic and lossless for the declared corpus.
- Adjudication covers every supplied claim rather than sampling convenient findings.
- Remediation qualification is separate from finding adjudication when a plausible defect and a
  safe patch require different proof.
- Every conversational transition has declared state and a consumer contract. Free-form discussion
  is not a topology.
- The graph has one explicit terminal domain result unless multi-output behavior is intentional and
  `sink_cardinality: any` is justified.

## Model and effort rubric

Start from a reliable baseline. Introduce heterogeneity only for a hypothesized correlated blind
spot, and keep downstream adjudicators fixed when isolating discovery changes. Change one meaningful
variable at a time when causal attribution matters.

A model or effort value is provisional until it completes the exact role reliably, produces the
required evidence, and fits the declared budget. Naming, recency, and general capability rankings
are not role-fit evidence. Uniformly raising reasoning effort is not an established quality
improvement, and unsupported model/effort pairs fail live preflight.

Qualification evidence is specific to the role, prompt, tools, effort, timeout, and frozen cases.
Do not convert one successful assignment into a general model ranking or copy it as a default for a
different role.

## Goal and acceptance template

Declare before execution:

- task and observable terminal result;
- exact known-positive and known-negative frozen cases;
- baseline and challenger fingerprints;
- required node validity and terminal-output behavior;
- promotion, failure, and rollback criteria;
- budget for latency, tokens/credits, and invalid runs.

Measure the dimensions relevant to the claim: recall, unique true positives, corroboration, false
positive burden, adjudicator rejection rate, evidence-source mix, invalid nodes/attempts, latency,
tokens/credits, and run-to-run variance. Team recall can remain stable while independent
corroboration falls, so measure both. Do not import a universal numeric threshold; each
configuration owns its budget and minimum acceptable result.

## Verification tiers

| Tier | Use |
| --- | --- |
| 0 | Load documents/schemas and run static doctor. |
| 1 | Run deterministic mock assertions on the real terminal result, schema-backed and schema-less paths, plugins, gates, and failure branches. |
| 2 | Qualify a substantially changed specialist on exact frozen source/base pairs against a fixed baseline. |
| 3 | Compare complete teams for production topology or model/effort changes, with frozen inputs, replication, reliability, and cost evidence. |

Routine generic configurations normally stop at deterministic validation. A live evaluation is
required only for a production multi-agent topology, model/effort profile, or other high-risk
behavior claim, or when the user explicitly requests it. Never launch one without explicit user
approval after deterministic checks are complete.

## Evidence provenance

The operational rules above synthesize these sources; an author need not consult them during normal
configuration work:

- Independent samples can add value without conversation:
  [Wang et al., 2023](https://arxiv.org/abs/2203.11171).
- Debate and multi-agent protocols are sensitive to tuning and should be compared with simpler
  baselines: [Smit et al., 2024](https://proceedings.mlr.press/v235/smit24a.html).
- Heterogeneous consensus can improve error independence, but diversity must be qualified rather
  than assumed: [Chen et al., 2024](https://aclanthology.org/2024.acl-long.381/).
- Workflow separation can create distinct objectives and evidence channels:
  [Huang et al., 2024](https://arxiv.org/abs/2312.13010).
- Orchestration introduces coordination, verification, and compliance failures:
  [Cemri et al., 2025](https://arxiv.org/abs/2503.13657).
- The Buddies frozen-case qualifications established the local guardrails on role-specific
  reliability, corroboration, cost, and non-generalization. They are evidence for the rubric, not
  a roster template.

Validated 2026-10-11. Re-check volatile runtime claims against
`roundtable/graph/config_meta.schema.yaml`, `roundtable/graph/model.py`,
`roundtable/runtime/agent_setup.py`, `roundtable/engine/agent_runner/run_loop.py`,
`roundtable/backend/mock_runner.py`, doctor tests, and the current qualification artifacts before
changing production guidance.
