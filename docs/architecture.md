# Architecture

Roundtable has a generic graph runtime, review-domain applications, one shipped
LLM adapter, and two shipped platform adapters. A `Configuration` is explicit
input to the engine; the engine does not read ambient configuration or branch on
a provider name.

## System map

```mermaid
flowchart TB
    User[CLI or library caller]
    Settings[settings and bundle discovery]
    Graph[graph Configuration]
    Plugins[bundle plugin facade]
    GenericApp[generic application service]
    ReviewApp[review transaction]
    Inputs[inputs, workspace, replay]
    Providers[repository provider contracts]
    ADO[Azure DevOps adapter]
    GitHub[GitHub.com adapter]
    Context[context and MCP preparation]
    Engine[engine scheduler and node handlers]
    Backend[backend contract]
    Copilot[Copilot SDK adapter]
    Mock[deterministic mock]
    Validation[validation and grounding]
    Domain[extraction and decision]
    Persistence[persistence and indexes]
    Reporting[reports]
    Delivery[projector and publisher contracts]
    Adoption[adoption records and analytics]
    Evaluation[evaluation ordering contract]

    User --> Settings
    Settings --> Graph
    Graph --> Plugins
    User --> GenericApp
    User --> ReviewApp
    GenericApp --> Engine
    GenericApp --> Persistence
    ReviewApp --> Inputs
    Inputs --> Providers
    Providers --> ADO
    Providers --> GitHub
    ReviewApp --> Context
    Context --> Engine
    Graph --> Engine
    Engine --> Backend
    Backend --> Copilot
    Backend --> Mock
    Engine --> Validation
    Validation --> Engine
    Engine --> ReviewApp
    ReviewApp --> Domain
    ReviewApp --> Persistence
    Persistence --> Reporting
    ReviewApp --> Delivery
    Delivery --> ADO
    Delivery --> GitHub
    ReviewApp --> Adoption
    Adoption --> ADO
    User --> Evaluation
    Evaluation --> ADO
```

The arrows distinguish contracts from implementations. `roundtable.backend`,
`roundtable.providers`, `roundtable.delivery`, `roundtable.adoption`, and the
core of `roundtable.evaluation` define separate extension boundaries. Copilot is
the only production backend; the mock is deterministic. Azure DevOps and
GitHub.com implement repository acquisition and publication. Adoption and
evaluation are Azure DevOps-only.

Configuration bundles register enrichers, extractors, validation gates,
projectors, and reports only through `roundtable.plugins`. That facade also
exposes deterministic simulation-transform registration for the mock review
path. Registration points inward: generic packages never import a shipped
bundle to discover its behavior.

## Chronological review flow

```mermaid
sequenceDiagram
    participant User
    participant CLI
    participant Bundle as Settings, bundle, graph
    participant Inputs
    participant Context as Context, capabilities, MCP
    participant Review
    participant Engine
    participant Backend
    participant Validate as Validation and grounding
    participant Domain as Extraction and decision
    participant Store as Persistence, records, reporting
    participant SideEffects as Publisher and ADO adoption

    User->>CLI: roundtable review ...
    CLI->>Bundle: Resolve settings and load Configuration
    Bundle->>Bundle: Import declared plugin module
    CLI->>Inputs: Resolve revision and materialize workspace
    CLI->>Context: Build frozen prompt context and tool bindings
    CLI->>Review: Start review transaction
    Review->>Engine: run(Configuration, source payloads)
    loop Ready nodes (DAG or bounded cyclic passes)
        Engine->>Backend: Execute LLM node
        Backend-->>Validate: Response or structured submission
        Validate-->>Engine: Accept or bounded retry feedback
    end
    Engine-->>Review: Terminal node output
    Review->>Domain: Extract domain result and decide verdict
    Domain-->>Review: Domain result, verdict, and exit decision
    Review->>Store: Atomically persist retained artifacts and index
    Store-->>CLI: Session and offline report inputs
    opt Explicit publication
        CLI->>SideEffects: Project and publish saved result
    end
    opt Real Azure DevOps PR review
        CLI->>SideEffects: Persist adoption record and apply label
    end
    CLI-->>User: Verdict, exit code, and session path
```

1. `roundtable.cli` is the provider-aware composition root. It resolves
   `roundtable.settings`, selects a bundle through `roundtable.bundle`, and asks
   `roundtable.graph` for a validated `Configuration`.
2. Graph loading imports only the plugin module declared by that configuration.
   Registrations flow through `roundtable.plugins`; graph structure, predicates,
   tool policy, publishing policy, and fingerprints remain in `roundtable.graph`.
3. `roundtable.inputs` constructs the exact source/base workspace and captures
   replay state in one of two acquisition modes. Local mode validates a clean
   committed repository, imports its exact required commits through a file-only
   profile into an isolated managed snapshot store keyed by local repository
   identity, and performs no provider, authentication, or network work. Remote
   mode accepts a provider URL and synchronizes a complete managed clone with
   fresh provider authorization. Both modes verify the complete reachable
   object closure before creating a network-disabled detached worktree owned by
   the leased managed store. Neutral repository identities and narrow provider
   capabilities live in `roundtable.providers`; platform authentication and
   publication live in `roundtable.ado` and `roundtable.github`. ADO alone owns
   adoption and evaluation.
4. `roundtable.context` builds the session header, deterministic enrichments,
   corpus injection, diff statistics, and optional hints. `roundtable.capabilities`
   inventories runtime tools; `roundtable.mcp` resolves and prewarms declared MCP
   servers. `roundtable.runtime` supplies agent identity, prompt files, and
   programmatic agent setup.
5. `roundtable.review` starts the review transaction. For workflow-neutral
   callers, `roundtable.application` instead validates source bindings, invokes
   the same engine, and persists a generic report without review semantics.
6. `roundtable.engine` schedules dependency-ready nodes and dispatches by
   declared `kind`. Source and `code_fn` nodes are deterministic; LLM nodes use a
   registered `roundtable.backend`. The engine receives the `Configuration`
   directly and has no ADO implementation dependency.
7. The Copilot SDK bridge is the shipped production backend. The mock backend
   implements the same request/result contract. Schema-backed LLM nodes complete
   only through the reserved structured-submission transport; schema-less nodes
   forward their first successful backend response unchanged.
8. `roundtable.validation` performs schema and registered semantic checks.
   `roundtable.grounding` can replace schema-declared source excerpts with
   checkout facts. `roundtable.consolidation` supplies a deterministic,
   domain-neutral fan-in reducer when a graph's configured code function uses it.
9. Review bundles use `roundtable.extraction`, `roundtable.types`, and
   `roundtable.decision` to interpret the terminal review-domain result and map
   its verdict to an exit code. These packages are not generic engine behavior.
10. `roundtable.persistence` writes atomic traces, graph snapshots, prompt dumps,
    retained tool facts, and usage. `roundtable.records` updates derived session
    indexes. `roundtable.reporting` reads persisted sessions into offline HTML;
    a bundle-selected report callback is registered through
    `roundtable.delivery`.
11. Publication is explicit. `roundtable.delivery` selects a projector and
    publisher; `roundtable.ado` owns PR checks, anchors, iterations, threads,
    labels, deduplication, and retraction. For a real ADO PR review, the ADO
    adoption adapter separately persists scoped v2 records and applies a discovery
    label, retaining strict v1 reading/encoding/retry compatibility.
    Publication embeds that record's metadata in the executive summary.
    `roundtable.github` instead owns GitHub REST metadata, verified RIGHT-side
    patches, review/issue comments, run ownership, and historical retraction.
    Its executive summary precedes findings, defaults to collapsed presentation,
    and describes selected comments rather than claiming completed delivery.
    Shared session reading, options, anchor values, and Markdown renderers live
    in `roundtable.delivery`, with ADO compatibility exports. The shipped graphs
    declare `publisher: auto`; only the CLI resolves that policy from saved PR
    provenance and passes a `PublicationTarget`. Explicit custom/null publishers
    and the unannotated legacy ADO default remain authoritative.
12. Replay prefers its recorded object bundle; its remote fallback rebuilds the
    provider capability from recorded provider-neutral identity and uses the
    same remote mode. Evaluation reviews before mutation through the neutral
    `roundtable.evaluation` ordering contract. Its ADO adapter stages both
    scratch refs through guarded REST operations, rolls back partial staging,
    and owns draft PRs and namespace-guarded cleanup.

Full PR capture pins both metadata commit IDs and their unique merge base. Remote
cache reuse is always protected by a per-repository lease and mandatory
authenticated fetch/prune; the cache is a transfer optimization, never stale
fallback authority. Explicit incremental review compares a named completed
review's source tree to the new source tree while retaining the original PR
target separately. Baseline eligibility belongs to input composition, not engine
scheduling. Saved scope flows unchanged through the shared context header, trace,
replay, publication, and adoption records. Each publication adapter owns freshness
checks, native anchors, and saved-run comment ownership. GitHub pins `head.sha`
and the actual live target tip, not its synthetic merge SHA or historical PR
`base.sha`. When that PR base differs, immutable target/source comparison patches
must match the PR patches before inline anchoring; unproven or capped patches
fall back explicitly. Patch reads are bracketed by live-target/source freshness
checks; historical retraction does not require live refs or comparisons.
Fork objects use the existing exact-SHA acquisition path.
There is no global baseline selector or aggregate full-PR verdict.

## Package responsibilities

| Class | Package | Responsibility |
|---|---|---|
| Generic core | `roundtable.application` | Workflow-neutral source binding, engine invocation, and persistence. |
| Boundary + adapters | `roundtable.backend` | Neutral backend registry, capabilities, execution policy, normalized outcomes, retention, and usage, alongside the shipped Copilot SDK and deterministic mock implementations. |
| Generic core | `roundtable.consolidation` | Pure, lossless, order-independent fan-in records and rendering. |
| Review infrastructure | `roundtable.context` | Review prompt context, session headers, deterministic enrichments, and registered enricher and extractor seams. |
| Generic core | `roundtable.engine` | Default DAG and opt-in cyclic scheduling, node-kind dispatch, attempts, executor selection, and run results. |
| Generic core | `roundtable.graph` | `Configuration`, graph loading, schema validation, predicates, fingerprints, plugin loading, and graph policies. |
| Generic core | `roundtable.grounding` | Opt-in schema-directed replacement of narrated excerpts with source facts. |
| Generic core | `roundtable.persistence` | Atomic session artifacts, graph snapshots, prompt dumps, tool redaction, traces, and usage summaries. |
| Generic core | `roundtable.providers` | Neutral repository, change-request, and revision identities plus a narrow ephemeral Git-authorization capability registry. |
| Generic core | `roundtable.utils` | Low-level JSON extraction compatibility helpers. |
| Generic core | `roundtable.validation` | Structured submission schemas, JSON Schema loading, diagnostics, gate registry, semantic pipeline, and retry feedback. |
| Review boundary | `roundtable.adoption` | Neutral adoption records and provider contract, strict ADO v1 compatibility and scoped v2 codecs, JSONL query, and offline report. |
| Review domain | `roundtable.decision` | Verdict vocabulary, rendering, and process-exit mapping. |
| Review domain | `roundtable.delivery` | Review-result projectors, reports, publisher/retraction contracts, registries, and compatibility Sink names. |
| Boundary + compatibility | `roundtable.evaluation` | Neutral review-before-mutation evaluation contract plus compatibility exports for the ADO implementation. |
| Review domain | `roundtable.extraction` | Typed review-domain result and finding extraction. |
| Review domain | `roundtable.review` | End-to-end review transaction, review agent inputs, acceptance checks, and trace overlays. |
| Review domain | `roundtable.types` | Shared severity, exploitability, and verdict vocabulary helpers. |
| Adapter | `roundtable.ado` | Azure DevOps repository provider, ephemeral Git authorization, publishing, adoption collection/recording, guarded REST evaluation refs and drafts, and cleanup. |
| Adapter | `roundtable.ado_client` | Shared ADO authentication, host allow-listing, URL construction, and REST transport primitives. |
| Adapter | `roundtable.github` | GitHub.com identity, shared REST/Git credential resolution, PR metadata, verified RIGHT-side anchors, issue/review comment publication and exact-run retraction. |
| Bundle/config | `roundtable.bundle` | Bundle discovery, active paths, prompt roots, and Roundtable home migration. |
| Bundle assets | `roundtable.configs` | Shipped Buddies and InspectorX graphs, prompts, schemas, gates, and plugin implementations. |
| Infrastructure | `roundtable.capabilities` | Static and authenticated runtime/tool capability inventory. |
| Infrastructure | `roundtable.inputs` | Local committed and synchronized provider-remote workspaces, Git context, PR metadata, frozen replay capture, and restoration. |
| Infrastructure | `roundtable.mcp` | Declarative MCP registry, bindings, tool inventory, ADO server selection, and prewarming. |
| Infrastructure | `roundtable.records` | Derived repository/session indexes over persisted artifacts. |
| Infrastructure | `roundtable.reporting` | Persisted-session loading, graph layout, tool-surface comparison, and self-contained HTML. |
| Infrastructure | `roundtable.runtime` | Agent identity, branding, system-prompt loading, MCP needs, and runtime agent setup. |
| Infrastructure | `roundtable.settings` | User/workspace settings, precedence, legacy environment aliases, and ADO auth selection. |
| Plugin assets | `plugins/roundtable` | Authored Agent Plugins 1.0 manifest and the single-source skill bodies for `roundtable-review` and `roundtable-evaluation-pr`. |

## Executor and finalization boundary

`Engine.run(Configuration, inputs)` validates the selected executor's topology
before acquiring backend resources. The default DAG executor preserves
asynchronous readiness. The opt-in cyclic executor derives disjoint bounded
regions from marked feedback edges, runs deterministic ready waves through one
worker pool, freezes external inputs, and publishes region outputs only at
finalization. The same topology analysis backs offline validation and cyclic
sink discovery; sinks are defined over forward dependencies.

Effective invocation entries deliver only explicit previous-pass feedback on
later passes to generic/review input builders, validation, and deterministic
handlers without mutating the authored configuration. A new pass clears all
local outputs and skips. Iteration limits are normal exits; unavailable feedback
and global activation cutoffs explicitly make a run incomplete.

`RunResult.results` stays a final per-node projection with explicit finalization
and skipped state. The ordered activation log separately carries pass/map-item
identity and all actual costs, attempts, and tools. Application and review persist
retained history and exit facts; accounting is over that history, not synthetic
accumulated final outcomes. Legacy artifacts remain readable. Both executors
reserve complete map footprints (items plus aggregate) against `max_steps`.
See [bounded cyclic authoring](cyclic-workflows.md) and
[ADR 0005](decisions/0005-bounded-cyclic-executor.md).

## Root boundaries and guards

| Module | Boundary |
|---|---|
| `roundtable.cli` | Provider-aware command parsing and composition; it is not engine core. |
| `roundtable.plugins` | The sole typed registration facade for bundle enrichers, extractors, gates, projectors, and reports. |
| `roundtable.import_boundary` | Shared AST import-denylist mechanism. |
| `roundtable.context_boundary`, `roundtable.persistence_boundary`, `roundtable.validation_boundary` | Doctor checks that generic packages do not import bundles or review-domain packages. |
| `scripts/check_package_boundaries.py` | Enforces cross-package imports through each top-level package facade and requires literal facade exports. |
| `roundtable.feedback` | Dependency-light deviation and retry-feedback value objects shared by validation and orchestration. |
| `roundtable.result_access` | Normalizes live and persisted result shapes for consumers. |
| `roundtable.simulation` | Registry for deterministic mock-output transforms. |
| `roundtable.artifact_worker` | Isolated artifact-operation worker used by command delegation. |
| `roundtable.review_skill_runtime` | Package-owned review planning and persisted-verdict briefing used by the explicit-review skill CLI commands. |
| `roundtable.copilot_plugin` | Static plugin-tree validation, wheel extraction, stable marketplace materialization, and Copilot registration. |
| `roundtable.updater`, `roundtable._update_helper`, `roundtable._update_support` | Feed/update orchestration, the isolated runtime-plus-plugin transaction, and its dependency-free state/locking primitives. |
| `roundtable._version` | Single source for the package version consumed by build and runtime metadata. |
| `roundtable.rebrand_guard` | Static guard against stale product naming. |

The generic core guards use a denylist because core packages have many valid
generic neighbors. `scripts/check_package_boundaries.py` separately enforces the
facade rule for every top-level package. Both checks run through the repository
pre-flight; the context, persistence, and validation guards also run through
`roundtable doctor`.

## Extension rule

Add an integration by implementing and registering the narrow contract it
needs. Do not introduce a universal provider, provider-name branches in the
engine, ambient configuration reads, or imports from generic core back into a
bundle or review-domain implementation.
