# Azure DevOps integration

Azure DevOps supports repository acquisition, publication, adoption, and
evaluation. [GitHub.com](github.md) also supports PR acquisition and publication;
adoption and evaluation remain Azure DevOps-only.

## Authentication

PR operations use `ROUNDTABLE_ADO_PAT` or `AZURE_DEVOPS_PAT` when configured.
The default `auto` mode otherwise uses the existing Azure CLI login. Feed
authentication is separate from PR authentication. Managed-clone Git operations
resolve this authorization afresh for every clone and fetch.

Roundtable supplies the complete HTTP Authorization header to Git through
`--config-env=http.extraheader=<Roundtable-owned environment variable>`. The
secret is not placed in argv, clone origins, configuration, traces, replay
artifacts, diagnostics, or exceptions, and is redacted if Git echoes it.
Terminal prompts, credential helpers, askpass, global/system Git configuration,
unsafe protocols, and hooks remain disabled. Authorization is provided only to
hosts accepted by the existing Azure DevOps host policy.

## Review and publication

A full URL contains the repository coordinates:

```text
roundtable review --pr <azure-devops-pr-url>
```

A provider-remote snapshot also works for input inspection:

```text
roundtable inputs --pr <azure-devops-pr-url>
```

Remote forms use only Roundtable's managed clone cache. The first use performs
one authenticated full clone. Every reuse acquires a per-repository lease,
restores a credential-free canonical origin, resolves fresh authorization,
fetches with pruning, and verifies the complete object closure reachable from
every required commit before creating a network-disabled detached worktree.
Authentication, synchronization, or completeness failure aborts the run rather
than using stale cache contents. Cache slots from the former partial-clone
layout are not reused and remain eligible for ordinary cache collection.

Local committed-snapshot mode is distinct:

```text
roundtable review <local-path>
roundtable inputs <local-path>
```

It requires a clean committed state and never interprets the configured remote
as an acquisition source or contacts it. Exact committed objects are imported
over a file-only transport into an isolated Roundtable-managed local snapshot
store. Repository-local configuration, hooks, remotes, refs, alternates,
non-committed attributes, checkout state, and dirty files are not copied, and
the managed store owns the detached review worktree under a lease. Numeric PR
IDs combined with local paths are not accepted.
Full remote reviews use
`git diff -M <captured-target>...<captured-source>`, never a clone's symbolic
tracking ref. The effective left tree is their unique merge base. Missing
objects/history, ambiguous merge bases, capture failures, and oversized Git
output stop the review rather than becoming an empty or partial diff.

For a follow-up, explicitly name the completed saved review:

```text
roundtable review --pr <azure-devops-pr-url> --since-review <saved-session>
```

If the first review covered target C1/source C2, the next source C3 is reviewed
as `git diff -M C2..C3`, not `C1...C3`. The saved PR snapshot remains C1/C3;
the separate incremental scope records C2/C3 and its parent run. A baseline
with findings can be eligible. Repository/PR identity, configuration/settings,
original target, full-PR merge base, and source ancestry must remain compatible.
Unsafe or unverified legacy baselines are refused; no automatic full fallback.
An empty net delta reports `NO_NEW_CHANGES` without agents or a new clean verdict.

The review skill selects this explicit baseline for eligible follow-ups in the
same conversation. It does not select the latest global session. Explicit full
reassessment omits `--since-review`. A delta approval applies only to that
interval and neither approves the whole PR nor resolves earlier findings.

`roundtable publish <session>` creates eligible finding threads from lowest to
highest configuration-declared severity, then creates the closed executive
summary last. Azure DevOps displays newer threads first, so readers see the
summary followed by findings from highest to lowest severity. Findings with equal
severity retain projector order in the UI. Finding footers link their source-agent
responses; the summary links the local session and its HTML report. All footer
paths are relative to the configured artifacts root, and `roundtable report`
resolves those references through that root from any working directory.
`unpublish` removes that session's watermarked findings and executive summary.
Fresh saved runs own independent comments; only republishing the same saved run
deduplicates. Earlier discussions, replies, and statuses remain historical.
PR-mode publication verifies the current PR identity and both captured commits
before posting, then checks again afterward. Detected drift is an explicit
failure/partial result, not atomic current-head coverage. Missing exact iteration
anchors produce scope-labelled general comments instead of invented line anchors.
Legacy publication without verified pinned provenance requires a new review;
ambiguous legacy retraction ownership is not guessed.
Dry runs preserve the current JSON and terminal-report semantics. Anchoring,
iteration tracking, deduplication, labels, and failure behavior remain in the
Azure DevOps adapter.

## Adoption

Every completed real Azure DevOps PR review with scope provenance persists a v2 adoption
record locally and attempts to write a discovery label:

```text
Roundtable-v2-<pep440-version>-<normalized-config>-<feed|local>
```

Recording failure does not alter the review verdict. Retry it with:

```text
roundtable adoption retry <session-dir>
```

When a review is published, its versioned adoption metadata is embedded in the
executive summary; adoption recording does not create a standalone PR comment.

Collection scans repositories and PR pages, checks labels, then reads threads
only for recognized labels. With `--out`, records stream to `<out>.partial`;
success atomically replaces the output and writes `<out>.audit.json`.

New readers support strict v1 records and scoped v2 records. Retry preserves
the saved record's version; no historical backfill occurs. Old v1-only tools
are not promised to read v2 carriers. Labels indicate review activity, not
current full-PR approval. Queries and reports distinguish `full`, `incremental`,
and `legacy` scope; v1 coverage is unspecified rather than inferred as full.
Finding totals count occurrences across recorded runs, not unique unresolved defects.

## Evaluation

`eval-pr` reviews first, stages both exact commits through guarded Azure DevOps
REST ref updates, creates an evaluation-only draft, and publishes the saved
result. Every per-ref staging result is checked; a partial result is rolled back
before failure and cannot create a draft PR. A post-draft publication failure
preserves the draft and refs for diagnosis. `eval-cleanup` abandons drafts and
removes only refs under `refs/heads/roundtable/eval/`. It never completes or
deletes a PR.

This supports a common postmortem question: could the defect have been detected
in review before the change reached production?

Recover a completed PR from its merge commit and evaluate its original source
and base:

```text
roundtable eval-pr --from-merge-commit <sha> --repo <ado-repository-url> --name <evaluation-name>
```

Evaluate a PR only up to one source-history checkpoint:

```text
roundtable eval-pr --from-pr <ado-pr-url> --at-commit <sha> --name <evaluation-name>
```

Evaluate an explicit source/base pair:

```text
roundtable eval-pr --from-commit <sha> --base <sha-or-ref> --repo <ado-repository-url> --name <evaluation-name>
```

Preview cleanup before abandoning the draft and removing its guarded branch:

```text
roundtable eval-cleanup --repo <ado-repository-url> --name <evaluation-name> --dry-run
```
