# CLI reference

| Command | Purpose |
|---|---|
| `run` | Run a configuration with repeated `--input KEY=PATH` source payloads. |
| `inputs` | Preview review inputs without AI. |
| `review` | Run a local or Azure DevOps PR review. |
| `publish` / `unpublish` | Publish or retract a saved review through its configured publisher. |
| `adoption collect` | Collect Azure DevOps v1/v2 records to JSONL. |
| `adoption query` | Aggregate collected records offline. |
| `adoption report` | Render a self-contained HTML report. |
| `adoption retry` | Retry one failed ADO adoption-label write. |
| `eval-pr` / `eval-cleanup` | Manage Azure DevOps evaluation drafts and guarded refs. |
| `view` | Show a saved review result. |
| `report` | Render a saved session as HTML. |
| `tools` | Inspect or compare saved tool surfaces. |
| `index` / `prune` | Maintain local artifact indexes and retention. |
| `skill` | Plan a plugin-driven review or summarize a completed verdict. |
| `doctor` | Validate configuration and runtime capabilities. |
| `update` | Inspect or install versions from the configured feed. |

Run `roundtable <command> --help` for authoritative flags. `--config` accepts
`buddies`, `inspectorx`, or a bundle directory.

Repository acquisition has two command shapes:

```text
roundtable review [local-path]
roundtable inputs [local-path]
roundtable review --pr <full-provider-pr-url>
roundtable inputs --pr <full-provider-pr-url>
```

The local and remote forms cannot be combined. Local mode defaults to the
current directory and imports only exact committed objects from a clean
repository into an isolated, file-only managed snapshot store; repository
configuration and checkout state are not copied, and its configured remote is
neither an acquisition source nor contacted. Remote mode accepts a full
provider PR URL and uses only Roundtable's freshly synchronized complete
managed clone.

Evaluation accepts `--from-pr <full-provider-pr-url>`. Commit/merge modes and
`eval-cleanup` require
`--repo <full-provider-repository-url>`; local repository paths are not
evaluation acquisition inputs.

`skill plan-review` validates a supported explicit-review request and prints the exact
package-runtime argument vector for one Buddies review. `skill brief-verdict` reads a
completed session and prints its canonical Judge claims as an actionability brief.
The installed `roundtable` Copilot plugin uses these runtime helpers. Managed
installations reject runtime/plugin-version drift before dispatch; there are no
standalone skill install, status, destination, or uninstall commands.

`view` and `report` accept either an absolute session path or a path relative to
Roundtable's configured artifacts root.

## Consecutive reviews

`review --since-review <saved-session>` reviews only net changes from that
review's source commit to the new source. The default without this flag remains
a full review. For target C1 and successive sources C2/C3, the ranges are
`C1...C2` then `C2..C3`. The CLI refuses incompatible/incomplete baselines,
changed target/merge-base geometry, and rewritten source ancestry before agents
run. It never silently widens an incremental request to full.

`NO_NEW_CHANGES` returns successfully without a new verdict or agent run.
Completed incremental results are labelled delta-only; earlier findings are not
automatically resolved. The review skill uses a known usable baseline from this
conversation, while an explicit full reassessment overrides that selection.
Each complete fresh review prints a copy-ready `next` command for its original
PR URL or local branch form. Replay, simulation, incomplete, and evaluation
runs do not print one.

`--since-review` cannot be combined with `--input-from`. Replay restores the
saved tool-visible workspace and repeats its exact saved corpus and scope,
including an incremental delta; it does not refresh the PR. `--session-reuse`
still controls validation retries within one run, not reuse of earlier reviews.

Saved local and commit-evaluation sessions include a portable Git bundle of the
required commits and their reachable objects/history, not just the changed-file
diff. Bundles have no fixed byte-size ceiling; capture and restore hash them
incrementally rather than loading the entire file into Python memory. Large
repositories still require sufficient disk space for the session bundle and
managed object store. Local bundle packing/import have no wall-clock timeout;
network synchronization and workspace checkout retain their own timeouts. Replay
verifies the recorded size and SHA-256 before importing a bundle; corrupt
artifacts fail rather than silently falling back to a remote.

The CLI displays compact packing, verification, and readiness stages on stderr.
Remote repositories reuse their managed clone cache and fetch updates on later
reviews, rather than cloning again while the entry remains cached. Each portable
session still captures its own bundle; clone caching does not eliminate that work.

### Supported modes

| Mode | Snapshot and consecutive-review behavior |
|---|---|
| Full provider PR URL | Full reviews pin both provider commit IDs after mandatory authenticated cache synchronization. Eligible follow-ups use `--since-review`. |
| Local committed branch | Full reviews pin HEAD and the locally selected base. Eligible follow-ups use `--since-review` and require a clean checkout. Base selection does not fetch a newer server target automatically. |
| Frozen session (`--input-from`) | Restores and repeats the saved full or incremental interval; does not capture new changes. |
| Evaluation (`eval-pr`) | Preserves the requested full/exact source-base review before draft creation; does not select an incremental baseline. |
| Generic graph (`run`) | Executes caller-supplied source payloads; does not construct a Git review interval. |

Uncommitted-only changes are not a new supported review mode.

## Adoption scope

`adoption query --group-by reviewScope` separates full, incremental, and
legacy records. Both `adoption query` and `adoption report` accept
`--review-scope all|full|incremental|legacy` (default `all`). Mixed-scope verdict
counts are historical scoped results, not current whole-PR approval. New PR
records use v2; supported v1 records keep their strict wire format and unspecified scope.
