---
name: roundtable-review
description: Run an explicitly requested code review of an Azure DevOps or GitHub.com PR or committed local branch diff, replay a complete frozen Roundtable session, or interpret a saved completed Roundtable verdict. Use for "review the code in this PR", "review my committed branch", or "replay this frozen review". Routes one review through Buddies. Do NOT use for reading, triaging, replying to, resolving, or implementing PR comments and reviewer feedback, including Roundtable-posted threads; those tasks do not request a new code review. Also exclude PR administration, evaluation-only drafts (roundtable-evaluation-pr), skill authoring (authoring-skills), Roundtable agent/config authoring (roundtable-agent-forge, roundtable-add-agent, roundtable-add-config), static file/module/function review, and routine implementation self-checks.
---

# Roundtable review

Run one user-requested review through Roundtable. Do not also perform a direct or specialist review.
Before any command, confirm that the request is to assess code changes, replay a frozen
review, or interpret a saved completed Roundtable session. A PR link or the word "review"
alone does not authorize a code review. Reading or advising on existing PR comments is
comment triage, even when the comments came from Roundtable. Leave this
workflow and inspect those threads directly; do not run the version probe, planner, or a
fresh review. If the user also explicitly requests a new code review, handle that separately.
If the requested action is ambiguous, clarify it before executing.

## Workflow

1. Translate the request into one supported mode:
   - full Azure DevOps or GitHub.com PR URL, passed as
     `roundtable review --pr <full-provider-pr-url>` (GitHub:
     `https://github.com/contoso/ExampleRepo/pull/42`);
   - clean local repository, optionally with an explicit base ref, reviewing committed
     `base...HEAD` as `roundtable review [local-path]` after Roundtable resolves the
     default base when omitted;
   - complete frozen Roundtable session via `--input-from`.
2. Choose coverage from evidence in this conversation:
   - First review, or an explicit full reassessment: full review, without `--since-review`.
   - Follow-up after further commits on the same PR/branch: pass the last usable saved
     session with `--since-review <session>`. Use only the path printed by the earlier
     completed review, not a registry hit or the latest global session.
   - Missing or ambiguous baseline: ask for the session or an explicit full-review choice.
   - Replay: retain `--input-from`; it repeats the frozen corpus, not fresh changes.
3. Before each helper command, run `roundtable --version`. Stop with `runtime-missing`
   when that command is not found. If bootstrap already ran, suggest opening a new
   terminal; otherwise point to `python scripts/bootstrap.py` from the current
   Roundtable checkout. If the command runs but fails, report its diagnostic.
4. Run `roundtable skill plan-review` with those inputs. It validates the boundary and
   prints the exact JSON `argv`; it never starts a review.
5. Show the planned command when clarification or confirmation is still needed. Otherwise execute
   that exact command once.
6. Add `--publish` only when the user explicitly requested publishing and the input is a PR.
7. After a completed review, repeat the version preflight, then run
   `roundtable skill brief-verdict` on the printed session directory.
8. Present the persisted coverage scope and every canonical Judge claim as an actionability brief:
   - **Address**: `yes`, `no`, `investigate`, or `optional`;
   - **Why**: the Judge disposition, severity, reason, and decisive evidence;
   - **How**: the remediation carried by the claim's `primarySourceFindingId` reviewer finding,
     and the limits that finding states. The Judge adjudicates claims and proposes no remediation.
9. Keep the printed saved-session path as the next baseline only when the review completed
   with accepted complete coverage. Findings do not make a completed review unusable.
   Do not advance the baseline after failure, dry-run, simulation, or `NO_NEW_CHANGES`.
10. Surface any consistency warnings emitted by the brief command. Do not reopen the code or launch
   another reviewer to overturn the Judge. A second code review requires a new explicit request.

## Boundaries

- The CLI validates baseline identity, configuration/settings, original target, full-review
  merge base, and source ancestry. If it refuses incremental mode, explain the reason and obtain
  an explicit full-review choice; never silently widen the review.
- Incremental `ReviewDiff` is `previousSource..newSource`. Unchanged earlier work may appear as
  context, not a new addition. A clean delta does not approve the whole PR or resolve old findings.
- `NO_NEW_CHANGES` means no agent run or fresh verdict; retain the last usable baseline.

- Reject dirty repositories and ask the user to commit first. The canonical local review is the
  committed `base...HEAD` diff. A local review neither requires nor contacts a remote.
- A PR review requires its full provider URL and no local repository argument. Do not translate
  numeric PR IDs or local clones into a remote request.
- Reject requests limited to files, modules, functions, snippets, or other static scopes.
- Reject incomplete frozen sessions rather than attempting a partial replay.
- Route exact-diff evaluation draft requests to `roundtable-evaluation-pr`.
- Never substitute another configuration for `buddies`.
- Never publish by inference. A review request alone is not publishing consent.
- Treat the accepted Judge payload as canonical for post-review advice. Do not call an upheld
  remediation `verified` when its recorded disposition is weaker.
- If the user supplies an existing completed session only, skip review execution and produce the
  actionability brief from that session.
- This skill executes reviews; use `authoring-skills`, `roundtable-agent-forge`,
  `roundtable-add-agent`, or `roundtable-add-config` for authoring work.
