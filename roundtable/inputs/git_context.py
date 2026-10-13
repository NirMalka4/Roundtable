"""git_context: the unified diff gatherer.
Single code path for local worktrees, clone worktrees, and live checkouts.

Produces the oracle-compatible git-context string (header + changed files +
unified diff), per-file git history, the rename-aware changed-file list, and
:class:`ContextMetadata` for reproducibility (source, target, comparison, and
effective base).

FIDELITY NOTES:
  * Diff uses ``-M`` (rename detection) and resolved full commit IDs. Full reviews
    use three-dot; incremental reviews explicitly compare two source trees.
  * The header string format is stable so the (already-built) context
    builder's ``Base:`` / ``-- Diff --`` parsing keeps working.
  * ``base_sha`` is the unique merge-base for three-dot, or the left endpoint for
    two-dot. Capture fails if an exact interval or complete output is unavailable.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from roundtable.types import require_commit_id

from ._gitexec import GitError, run_git

MAX_HISTORY_FILES = 20

Mode = Literal["managed-snapshot"]
Comparison = Literal["three-dot", "two-dot"]

# Fallback when a caller omits ``mode``. The workspace resolver reports the
# authoritative mode for every ``--pr`` / URL review; the only mode-less caller is
# an in-place local review, which is a live checkout of the working tree's HEAD.
_DEFAULT_MODE: Mode = "managed-snapshot"


class GitCaptureError(RuntimeError):
    """Raised when immutable, complete Git context cannot be captured."""


# ── Dataclasses ──────────────────────────────────
@dataclass
class ReviewContextOptions:
    worktree_path: str
    repo_name: str
    target_branch: str
    source_branch: str
    # Omitted source means committed HEAD, not dirty working-tree contents.
    source_sha: str | None = None
    mode: Mode | None = None
    target_sha: str | None = None
    comparison: Comparison = "three-dot"


@dataclass
class ContextMetadata:
    snapshot_sha: str
    base_branch: str
    source_branch: str
    diff_command: str
    snapshot_timestamp: str
    worktree_path: str
    changed_file_count: int
    diff_line_count: int
    mode: Mode
    base_sha: str | None
    target_sha: str | None = None
    comparison: Comparison = "three-dot"


@dataclass
class ReviewContextResult:
    git_context: str
    git_history: str
    changed_files: list[str]
    metadata: ContextMetadata


# ── Ref resolution ──────────────────────────────────────────────────────────
def resolve_target_ref(cwd: str, branch: str) -> str:
    """Resolve a branch name to a ref that exists in ``cwd``'s object store.

    Probes ``origin/{b}`` (local clone), ``{b}`` (bare cache), and the explicit
    ref forms, in order of likelihood. Raises ``ValueError`` if none resolve.
    """
    return _resolve_target(cwd, branch)[0]


def _resolve_target(cwd: str, branch: str) -> tuple[str, str]:
    """Resolve the readable target ref and its commit in the same invocation."""
    clean_branch = re.sub(r"^refs/heads/", "", branch)
    clean_branch = re.sub(r"^origin/", "", clean_branch)

    candidates = [
        f"origin/{clean_branch}",
        clean_branch,
        f"refs/heads/{clean_branch}",
        f"refs/remotes/origin/{clean_branch}",
    ]

    for candidate in candidates:
        try:
            return candidate, _resolve_sha(cwd, candidate)
        except GitError:
            continue

    raise ValueError(
        f"Target ref '{clean_branch}' not found. Tried: {', '.join(candidates)}. "
        "Ensure the target branch is fetched."
    )


def resolve_default_base_branch(
    cwd: str,
    candidate_names: Sequence[str] = ("main", "master", "develop", "trunk"),
) -> str | None:
    """Detect a repository's default base branch (the single detection SoT).

    The diff base otherwise defaults to the literal ``'main'``, which silently
    degrades to an empty review on repos whose mainline is ``master``/``develop``
    (see :func:`resolve_target_ref`, which raises when ``main`` does not resolve).

    Resolution order:
      1. The remote's advertised default branch via
         ``git symbolic-ref --quiet --short refs/remotes/origin/HEAD`` —
         authoritative for cloned repos regardless of the branch name.
      2. Probe common default names as a remote-tracking (``origin/<name>``) or
         local (``<name>``) ref, so repos without an ``origin/HEAD`` symref — or
         without an ``origin`` remote at all — still resolve.

    Returns a *bare* branch NAME (no ``origin/`` prefix) suitable for
    :func:`resolve_target_ref`, or ``None`` when nothing matches.
    """
    # 1. Remote's advertised default branch (origin/HEAD symref).
    try:
        out = run_git(
            ["symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
            cwd,
            timeout=5.0,
        ).stdout.strip()
        name = re.sub(r"^origin/", "", out)
        if name:
            return name
    except Exception:
        pass  # origin/HEAD not set — fall through to probing common names

    # 2. Probe common names as remote-tracking or local refs.
    for name in candidate_names:
        for ref in (f"origin/{name}", name):
            try:
                run_git(["rev-parse", "--verify", "--quiet", ref], cwd, timeout=5.0)
                return name
            except Exception:
                continue
    return None


def determine_base_branch(cwd: str) -> str:
    """Back-compat adapter over :func:`resolve_default_base_branch` (the single
    base-branch detection SoT). Preserves the legacy contract: always returns a
    usable, ``origin/``-prefixed ref, falling back to ``origin/main`` when nothing
    is detected (e.g. a non-git directory).
    """
    detected = resolve_default_base_branch(cwd)
    return f"origin/{detected}" if detected else "origin/main"


# ── Changed-file extraction (rename-aware) ──────────────────────────────────
_DIFF_GIT_RE = re.compile(r"^diff --git a/.+? b/(.+)")


def extract_changed_files(diff: str) -> list[str]:
    """Extract changed file paths from a unified diff (new-path side for renames)."""
    files: list[str] = []
    seen: set[str] = set()
    for line in diff.split("\n"):
        m = _DIFF_GIT_RE.match(line)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            files.append(m.group(1))
    return files


# ── Helpers ─────────────────────────────────────────────────────────────────
def _resolve_sha(cwd: str, ref: str) -> str:
    """Resolve ``ref`` (a SHA or ``HEAD``) to a full commit SHA in ``cwd``."""
    out = run_git(
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        cwd,
        timeout=5.0,
    ).stdout.strip()
    return require_commit_id(out)


def _resolve_supplied_commit(cwd: str, sha: str) -> str:
    resolved = _resolve_sha(cwd, require_commit_id(sha))
    if resolved != sha:
        raise ValueError(f"{sha} is not a commit object")
    return resolved


def _effective_mode(opts: ReviewContextOptions) -> Mode:
    """Authoritative workspace mode when supplied, else the managed-snapshot default."""
    return opts.mode or _DEFAULT_MODE


def _compute_merge_base_sha(cwd: str, target_sha: str, snapshot_sha: str) -> str:
    result = run_git(
        ["merge-base", "--all", target_sha, snapshot_sha], cwd, timeout=5.0, check=False
    )
    if result.returncode not in (0, 1):
        raise GitError(
            ["merge-base", "--all", target_sha, snapshot_sha], result.returncode, result.stderr
        )
    bases = result.stdout.splitlines()
    if not bases:
        raise ValueError(f"No merge base between {target_sha} and {snapshot_sha}")
    if len(bases) != 1:
        raise ValueError(
            f"Multiple merge bases between {target_sha} and {snapshot_sha}; "
            "a unique merge base is required"
        )
    return require_commit_id(bases[0])


def _capture_file_history(cwd: str, repo_name: str, files: list[str], snapshot_sha: str) -> str:
    if not files:
        return ""
    parts: list[str] = [f"\n=== Repository: {repo_name} ==="]
    for file in files:
        out = run_git(
            ["log", "--oneline", "-10", snapshot_sha, "--", file], cwd, timeout=15.0
        ).stdout.strip()
        if out:
            parts.append(f"\n--- {file} ---\n{out}")
    return "\n".join(parts) if len(parts) > 1 else ""


def _now_iso() -> str:
    # ISO-8601 UTC with millisecond precision and a 'Z' suffix.
    now = datetime.datetime.now(datetime.UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _empty_result(
    opts: ReviewContextOptions,
    target_ref: str,
    snapshot_sha: str,
    diff_command: str,
    base_sha: str,
    target_sha: str,
) -> ReviewContextResult:
    return ReviewContextResult(
        git_context="No changes detected.",
        git_history="",
        changed_files=[],
        metadata=ContextMetadata(
            snapshot_sha=snapshot_sha,
            base_branch=target_ref,
            source_branch=opts.source_branch,
            diff_command=diff_command,
            snapshot_timestamp=_now_iso(),
            worktree_path=opts.worktree_path,
            changed_file_count=0,
            diff_line_count=0,
            mode=_effective_mode(opts),
            base_sha=base_sha,
            target_sha=target_sha,
            comparison=opts.comparison,
        ),
    )


# ── Main gatherer ───────────────────────────────────────────────────────────
def gather_review_context(opts: ReviewContextOptions) -> ReviewContextResult:
    """Capture a pinned committed diff, or raise :class:`GitCaptureError`."""
    try:
        return _gather_inner(opts)
    except Exception as err:
        raise GitCaptureError(
            f"Failed to capture git context for {opts.repo_name} in {opts.worktree_path}: {err}"
        ) from err


def _gather_inner(opts: ReviewContextOptions) -> ReviewContextResult:
    cwd = opts.worktree_path

    if opts.comparison not in ("three-dot", "two-dot"):
        raise ValueError(f"Unsupported comparison: {opts.comparison!r}")
    if opts.comparison == "two-dot" and opts.target_sha is None:
        raise ValueError("two-dot comparison requires an explicit target_sha baseline")
    for supplied in (opts.source_sha, opts.target_sha):
        if supplied is not None:
            require_commit_id(supplied)

    # Branches are display labels once the source and target commits are pinned.
    if opts.target_sha is None:
        target_ref, target_sha = _resolve_target(cwd, opts.target_branch)
    else:
        target_ref = opts.target_branch
        target_sha = _resolve_supplied_commit(cwd, opts.target_sha)
    snapshot_sha = (
        _resolve_supplied_commit(cwd, opts.source_sha)
        if opts.source_sha is not None
        else _resolve_sha(cwd, "HEAD")
    )
    base_sha = (
        _compute_merge_base_sha(cwd, target_sha, snapshot_sha)
        if opts.comparison == "three-dot"
        else target_sha
    )
    separator = "..." if opts.comparison == "three-dot" else ".."
    diff_range = f"{target_sha}{separator}{snapshot_sha}"
    diff_command = f"git diff -M {diff_range}"

    name_only = run_git(["diff", "-M", "--name-only", diff_range], cwd, timeout=30.0).stdout
    changed_files = [ln for ln in name_only.strip().split("\n") if ln]

    if not changed_files:
        return _empty_result(opts, target_ref, snapshot_sha, diff_command, base_sha, target_sha)

    raw_diff = run_git(["diff", "-M", diff_range], cwd, timeout=30.0).stdout

    # Step 4: format (oracle-compatible header).
    header = (
        f"=== Repository: {opts.repo_name} | Base: {target_ref} | HEAD: {opts.source_branch} ==="
    )
    git_context = (
        f"{header}\n-- Changed Files --\n{chr(10).join(changed_files)}\n\n"
        f"-- Diff --\n{raw_diff.strip()}"
    )

    # Step 5: per-file history (cap at MAX_HISTORY_FILES).
    git_history = _capture_file_history(
        cwd, opts.repo_name, changed_files[:MAX_HISTORY_FILES], snapshot_sha
    )

    # Step 6: metadata.
    metadata = ContextMetadata(
        snapshot_sha=snapshot_sha,
        base_branch=target_ref,
        source_branch=opts.source_branch,
        diff_command=diff_command,
        snapshot_timestamp=_now_iso(),
        worktree_path=cwd,
        changed_file_count=len(changed_files),
        diff_line_count=len(raw_diff.split("\n")),
        mode=_effective_mode(opts),
        base_sha=base_sha,
        target_sha=target_sha,
        comparison=opts.comparison,
    )

    return ReviewContextResult(
        git_context=git_context,
        git_history=git_history,
        changed_files=changed_files,
        metadata=metadata,
    )
