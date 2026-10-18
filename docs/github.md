# Review and publish on GitHub.com

Roundtable can review same-repository and fork PRs on GitHub.com, then publish or
retract comments from the saved session. A PR URL is sufficient; you do not need
a local checkout. GitHub Enterprise, local-branch-to-GitHub publication, adoption,
evaluation drafts, approvals/change-request votes, CI automation, and merging
are not supported.

## Credentials and permissions

Install Roundtable using the [installation guide](installation.md). GitHub
credentials resolve in this order:

1. `GH_TOKEN`
2. `GITHUB_TOKEN`
3. `gh auth token --hostname github.com`, using an existing `gh` sign-in

Environment tokens work without `gh`. Use a fine-grained personal access token
with access to the base repository, **Contents: read** for acquisition and live
target-ref verification, and
**Pull requests: write** for publication/retraction, plus GitHub's implicit
metadata access. Organization policy may require approval or SSO authorization.
The authenticated account must be allowed to comment on the target PR.
Copilot's sign-in and entitlement are separate.

The REST client sends credentials only to `api.github.com`; redirects are
refused, and paginated links must stay on that host and resource. HTTPS Git
authorization uses the same credential resolver, passed ephemerally through the
guarded Git process boundary for `github.com`. Tokens are not put in command
arguments, clone origins, Git configuration, replay files, or diagnostics.
Safe GETs have bounded retries; POSTs are never blindly retried.

Creating an acceptance fixture needs separate repository-creation/content-write
privileges. Runtime review and publication do not need those privileges.

## Capture and review the PR

Replace this synthetic URL with your PR:

```text
roundtable inputs --pr https://github.com/contoso/ExampleRepo/pull/42
roundtable review --pr https://github.com/contoso/ExampleRepo/pull/42 --config buddies
```

`inputs` prints the captured diff. `review` prints the verdict and saved-session
path. It pins the exact PR `head.sha` and live target branch tip, never GitHub's
synthetic merge commit. Fork heads use the base repository's existing exact-SHA acquisition
path. Authentication, fetch, object closure, and unique merge-base checks must
succeed before a network-disabled detached execution worktree is created.

GitHub's PR `base.sha` can remain historical after the target branch advances.
Capture reads the base repository's live `git/ref/heads/<target-branch>` commit
before acquiring a workspace and saves that actual target as `baseSha`/`targetSha`.
The local three-dot review computes its unique merge base from these exact
source/target commits. A historical PR base does not block a fresh review.
Unavailable or invalid live refs still fail explicitly, without falling back
to PR metadata. The source remains the PR's exact `head.sha`, not the synthetic
merge or a separately moving fork branch. No extra read access to the fork is
needed.

Review only a subsequent source-tree interval with an explicit completed baseline:

```text
roundtable review --pr https://github.com/contoso/ExampleRepo/pull/42 --since-review <saved-session>
```

The original target must be unchanged and the old source must be an ancestor.
Repository/PR identity, configuration, settings, and full-review merge base must
match. An invalid baseline is refused, not silently widened to a full review.
`NO_NEW_CHANGES` means no new verdict. Incremental coverage is explicitly labelled
as a delta; it does not approve the whole PR or resolve historical findings.

Replay restores the saved repository objects and tool-visible context or fails:

```text
roundtable review --input-from <saved-session>
```

Local committed reviews remain provider-free and offline, even when their
configured remote happens to name GitHub.

## Preview, publish, and retract a saved run

```text
roundtable publish <saved-session> --dry-run --min-severity medium
roundtable publish <saved-session> --min-severity medium
roundtable unpublish <saved-session> --dry-run
roundtable unpublish <saved-session>
```

Inspect `<saved-session>/threads.json` before publication: each planned comment
names its endpoint family, captured commit, path/range, body, ownership, and any
fallback reason. The severity floor removes individual comments, not findings
from the executive summary. InspectorX and Buddies retain their own rendering
voices. Publication still enforces projection/parity, topology, configuration
identity/fingerprint, and drift checks; changing shipped graphs to `publisher:
auto` or updating bundled renderers does not waive an older session's
fingerprint mismatch. Capture a fresh baseline with the updated bundle before
starting a new incremental series.

Both shipped graphs select the adapter from saved PR provenance. Explicit custom
publishers and explicit null remain authoritative. Built-in publisher/target
mismatches are errors; unannotated custom graphs retain the legacy ADO default.
An override may name only the same full GitHub PR URL.

For a fresh run, the executive summary is the first prepared and posted comment,
before inline findings or timeline fallbacks. It is a default-collapsed HTML
`<details>` block; its `<summary>` retains the renderer's human-readable verdict
title, including Buddies' ruling explanation. Expanding it shows the full
summary, run/snapshot/scope labels, coverage warnings, and severity accounting.
Collapsed does **not** mean resolving a review thread or closing the PR.

The summary describes **selected** comments, not confirmed delivery. A later
write can fail or remain ambiguous after the summary has posted; the per-comment
results are the delivery record. The same order and collapsed payload appear in
dry-run JSON. Custom renderers keep their existing contract; renderers needing
planned-versus-posted wording can supply the optional `render_planned_summary`
variant. ADO retains its existing presentation and wording.

For a new real PR review, publication can be chained with explicit consent:

```text
roundtable review --pr https://github.com/contoso/ExampleRepo/pull/42 --config buddies --publish
```

Review `--dry-run` and `--simulate` never chain publication. Mock sessions contain
synthetic evidence, not a model review; standalone publication is a separate
explicit operation suitable only for an authorized synthetic acceptance fixture.

### Inline comments and timeline fallbacks

Only verified source-tree **RIGHT** diff lines are used. Single-line review
comments use `line` and `side`; multiline comments also use `start_line` and
`start_side`. All carry the captured `commit_id`; deprecated `position` is not
used. Renames use the current source path.

Deleted/binary files, invalid/out-of-diff/cross-hunk ranges, missing or truncated
patches, incomplete file listings, and GitHub's 3,000-file listing limit cannot
establish an anchor. Those findings become **Timeline fallback** issue comments
with the original location and an explicit reason, never an invented LEFT anchor
or a silently dropped finding. Summary/general comments use issue comments;
inline findings use review comments.

When PR `base.sha` differs from the captured live target, inline eligibility also
requires the immutable `/compare/<targetSHA>...<sourceSHA>` response to identify
that exact comparison. For full reviews, its merge base must match the saved
review's effective base. Only complete file patches byte-identical to the current
PR patches (including path/status/blob/rename identity) retain RIGHT anchors.
Other files become labelled timeline fallbacks; one mismatching file does not
discard verified anchors for another. Missing, malformed or truncated comparison
patches and the [compare API's 300-file cap](https://docs.github.com/en/rest/commits/commits#compare-two-commits)
cannot prove anchors. A failed compare request aborts publication explicitly
before writes rather than hiding an API error.

Bodies are conservatively limited to 65,536 UTF-8 bytes including an intact
ownership wrapper. Long text is labelled as truncated. Visible coverage notices
distinguish full snapshots, incremental deltas, and incomplete/unknown coverage.

### Ownership and recovery

Every comment carries versioned provider/repository/PR, head/base, scope, run,
semantic finding, body-integrity, and authenticated-author identity. Publishing
the same saved run deduplicates against both fully paginated comment collections.
A different saved run owns independent comments even with identical findings.
Deduplication does not edit or move already published comments. Re-publishing an
older run preserves its existing IDs, bodies, and timeline order; it does not
retroactively collapse or reorder its summary.

New publication requires an open PR, the same PR head, and a live target-ref tip
equal to the saved target—not equality with historical PR `base.sha`. These
checks bracket patch reads
(including dry-run previews) and run again after writes. Ref-read failures never
fall back to cached PR metadata. Mid-write drift is an explicit partial/stale
failure, not atomic current-head coverage. Transport failures may mean a POST
landed: Roundtable reconciles by exact ownership instead of retrying the POST.
Unresolved ambiguity stops further writes and exits nonzero. Authentication,
permission, rate-limit, validation, and server failures are not permission to
switch endpoint types. Structured request/rate-limit details are reported when
available; raw credential-bearing error bodies are not.

Read the printed per-comment results and `github-publish-results.json` (or
`github-unpublish-results.json`) before resuming the same saved run. Do not make
a new run merely to retry a partial publication.

Unpublish lists both collections and deletes only exact matching IDs from that
run and authenticated author. Replies, unmarked sentinels, edited/malformed
markers, other authors, and other runs are preserved. It never deletes a whole
review. Historical retraction remains available after head/base movement or PR
closure or deletion of the head repository/branch. Retraction never requires
live-ref freshness. A verified matching ID disappearing before DELETE is idempotent;
inaccessible targets or incomplete listings are errors, not “already absent.”

## Opt-in live acceptance

Live exercises are not part of pytest or `python scripts/gates.py`. Use an
explicitly authorized disposable private repository containing synthetic code
only, and retain its unmerged PR for inspection. Never exercise writes against
an unrelated public fork.

The checkout-local helper reads/fetches the requested PR and produces a completed
Buddies session through the registered mock, normal schemas, and gates. It
never publishes. Run it only against your authorized synthetic fixture:

```text
python scripts/github_acceptance_session.py --pr https://github.com/contoso/ExampleRepo/pull/42 --artifacts-dir <acceptance-artifacts>
```

The fixture should have `src/calculator.py` RIGHT diff lines 4 and 9–10;
`--path` selects a different synthetic source path. The helper includes one
single-line finding at 4, one multiline finding at 9–10, one low finding at 5,
and one out-of-diff finding at 100000. Its intent, evidence, and provenance
explicitly identify the mock. Remedy Scout withholds its synthetic drafts
rather than inventing successful tool reads. Check `reviewComplete: true` in
the saved trace before continuing. With `--min-severity medium`, expect two
review comments, one labelled timeline fallback, and one summary. An optional
`--since-review` selects a compatible completed mock baseline.

Capture a legitimate mock-produced session at the fixture's real PR snapshot;
do not edit a real-run trace, fabricate provenance, or bypass validation. Include
a single-line location, a multiline location, a below-threshold finding, and an
out-of-diff source location. Then:

1. Preview publication; verify no remote IDs were created.
2. Publish and read back both comment collections; inspect actual rendered
   Files changed anchors and exact head commit.
3. Republish the same session and verify unchanged IDs/counts.
4. Create a distinct saved run and verify independent ownership.
5. Add unmarked timeline/reply sentinels. Preview and unpublish only the first
   run; read back IDs to verify the sentinels and second run survived.
6. Advance head and base separately; old sessions must not publish. Historical
   retraction must still work.
7. Exercise explicit incremental review at a fixed target and inspect its
   current-PR coordinates and delta coverage labels.
8. Run one real Copilot `review --publish`, then unpublish that returned session.
9. Acquire a small public fork PR read-only and verify exact head/base object
   closure; never publish to it.

Keep evidence session-local: exact commits, redacted commands, inventories/IDs,
session paths, and rendered-anchor observations. Retain the repository and PR;
cleanup only specifically identified owned/probe comments, never merge or
enable auto-merge.
