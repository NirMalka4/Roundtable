"""Versioned capture and restoration of an exact review workspace context."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from roundtable._version import __version__
from roundtable.providers import (
    ProviderId,
    RepositoryIdentity,
    get_git_authorization_resolver,
    get_provider,
    identify_change_request,
)
from roundtable.types import (
    REVIEW_INPUT_SHA_KEY,
    REVIEW_SCOPE_KEY,
    ReviewScope,
    require_commit_id,
    review_input_sha,
)

from ._gitexec import GIT_POLICY_VERSION, GitError, GitProfile, run_git
from .ado_identity import AdoIdentity
from .workspace import (
    CloneError,
    WorkspaceError,
    WorkspaceRequest,
    WorktreeError,
    build_bundle_workspace,
    build_review_workspace,
)
from .workspace.remote_url import canonical_ado_identity, normalize_remote_url

if TYPE_CHECKING:
    from roundtable.settings import WorkspaceSettings

REPLAY_CONTEXT_VERSION = 3
REPLAY_CONTEXT_FILE = "replay-context.json"
REQUIRED_SESSION_FILES = (
    REPLAY_CONTEXT_FILE,
    "source-payloads.json",
    "configuration.json",
    "trace.json",
)

_SHA = re.compile(r"^[0-9a-fA-F]{40,64}$")


class ReplayError(RuntimeError):
    """The saved replay contract is invalid or cannot be restored exactly."""


@dataclass(frozen=True)
class ReplayRepository:
    name: str
    fetch_url: str
    normalized_remote_url: str


@dataclass(frozen=True)
class ReplayRevision:
    mode: str
    source_sha: str
    base_sha: str
    source_branch: str
    base_branch: str
    target_sha: str | None = None


@dataclass(frozen=True)
class ReplayHintArtifact:
    recorded_path: str
    pointer_path: str
    grant_dir: str


@dataclass(frozen=True)
class ReplayObjectBundle:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class ReplayContext:
    version: int
    repository: ReplayRepository
    revision: ReplayRevision
    ado_identities: tuple[AdoIdentity, ...]
    changed_files: tuple[str, ...]
    session_header: str
    recorded_workspace_path: str
    producer_version: str = __version__
    hint_artifact: ReplayHintArtifact | None = None
    provider_identities: tuple[RepositoryIdentity, ...] = ()
    review_scope: ReviewScope | None = None
    object_bundle: ReplayObjectBundle | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "producerVersion": self.producer_version,
            "repository": {
                "name": self.repository.name,
                "fetchUrl": self.repository.fetch_url,
                "normalizedRemoteUrl": self.repository.normalized_remote_url,
            },
            "revision": {
                "mode": self.revision.mode,
                "sourceSha": self.revision.source_sha,
                "baseSha": self.revision.base_sha,
                "sourceBranch": self.revision.source_branch,
                "baseBranch": self.revision.base_branch,
            },
            "changedFiles": list(self.changed_files),
            "sessionHeader": self.session_header,
            "workspacePath": self.recorded_workspace_path,
            "hintArtifact": (
                {
                    "recordedPath": self.hint_artifact.recorded_path,
                    "pointerPath": self.hint_artifact.pointer_path,
                    "grantDir": self.hint_artifact.grant_dir,
                }
                if self.hint_artifact is not None
                else None
            ),
        }
        if self.revision.target_sha is not None:
            payload["revision"]["targetSha"] = self.revision.target_sha
        if self.review_scope is not None:
            payload[REVIEW_SCOPE_KEY] = self.review_scope.to_dict()
        payload["providerIdentities"] = [
            identity.to_dict() for identity in self.provider_identities
        ]
        payload["gitPolicyVersion"] = GIT_POLICY_VERSION
        payload["objectBundle"] = (
            {
                "path": self.object_bundle.path,
                "size": self.object_bundle.size,
                "sha256": self.object_bundle.sha256,
            }
            if self.object_bundle
            else None
        )
        return payload


def _provider_identity(identity: AdoIdentity) -> RepositoryIdentity:
    extensions = {
        "organization": identity.org,
        "project": identity.project,
        "remoteUrl": identity.remote_url,
    }
    if identity.repository_id is not None:
        extensions["repositoryId"] = identity.repository_id
    if identity.project_id is not None:
        extensions["projectId"] = identity.project_id
    return RepositoryIdentity(
        provider=ProviderId("azure_devops"),
        host=identity.host,
        locator=f"{identity.org}/{identity.project}/{identity.repo_name}",
        display_name=identity.repo_name,
        canonical_url=identity.remote_url or None,
        extensions=extensions,
    )


def _ado_identity(identity: RepositoryIdentity) -> AdoIdentity | None:
    if str(identity.provider) != "azure_devops":
        return None
    extensions = identity.extensions
    parts = identity.locator.split("/", 2)
    org = str(extensions.get("organization") or (parts[0] if len(parts) == 3 else ""))
    project = str(extensions.get("project") or (parts[1] if len(parts) == 3 else ""))
    if not org or not project:
        raise ReplayError("Azure DevOps provider identity requires organization and project")
    return AdoIdentity(
        org=org,
        project=project,
        repo_name=identity.display_name,
        remote_url=str(extensions.get("remoteUrl") or ""),
        host=identity.host,
        repository_id=_extension_string(extensions, "repositoryId"),
        project_id=_extension_string(extensions, "projectId"),
    )


def _extension_string(extensions: Any, key: str) -> str | None:
    value = extensions.get(key)
    if value is not None and not isinstance(value, str):
        raise ReplayError(f"provider identity extension {key} must be a string")
    return value


@dataclass(frozen=True)
class ReplaySession:
    session_dir: Path
    context: ReplayContext
    source_payloads: dict[str, str]
    graph_config_sha: str | None


@dataclass(frozen=True)
class RestoredReplay:
    session: ReplaySession
    workspace: Any


def _git_bytes(repo: Path, args: list[str], *, input_data: bytes | None = None) -> bytes:
    try:
        result = run_git(
            args,
            str(repo),
            input_data=input_data,
            timeout=120,
            profile=GitProfile.BUNDLE if args and args[0] == "bundle" else None,
        )
    except (OSError, GitError) as err:
        raise ReplayError(f"git {' '.join(args)} failed: {err}") from err
    return result.stdout_bytes


def _bundle_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _report_progress(progress: Callable[[str], None] | None, message: str) -> None:
    if progress is not None:
        progress(message)


def _bundle_size(size: int) -> str:
    if size >= 1024**3:
        return f"{size / 1024**3:.1f} GiB"
    return f"{size / 1024**2:.1f} MiB"


def _capture_object_bundle(
    repo: Path,
    session_dir: Path,
    required: tuple[str, ...],
    progress: Callable[[str], None] | None,
) -> ReplayObjectBundle:
    session_dir.mkdir(parents=True, exist_ok=True)
    bundle_path = session_dir / "replay-objects.bundle"
    namespace = uuid.uuid4().hex
    refs: list[str] = []
    bundle = None
    try:
        for index, sha in enumerate(required):
            ref = f"refs/roundtable/replay/{namespace}/{index}"
            run_git(["update-ref", ref, sha], str(repo))
            refs.append(ref)
        _report_progress(progress, "[1/3] Packing Git history (large repos may take minutes)")
        run_git(
            ["bundle", "create", str(bundle_path), *refs],
            str(repo),
            timeout=None,
            profile=GitProfile.BUNDLE,
        )
        size = bundle_path.stat().st_size
        _report_progress(progress, f"[2/3] Verifying replay bundle ({_bundle_size(size)})")
        bundle = ReplayObjectBundle(bundle_path.name, size, _bundle_sha256(bundle_path))
        _report_progress(progress, f"[3/3] Replay bundle ready ({_bundle_size(size)})")
        return bundle
    finally:
        if bundle is None:
            bundle_path.unlink(missing_ok=True)
        for ref in refs:
            run_git(["update-ref", "-d", ref], str(repo), check=False)


def _safe_relative_path(value: str) -> PurePosixPath:
    if not value or "\x00" in value or "\\" in value:
        raise ReplayError(f"unsafe replay path: {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ReplayError(f"unsafe replay path: {value!r}")
    if path.parts[0].endswith(":"):
        raise ReplayError(f"unsafe replay path: {value!r}")
    return path


def _sanitize_network_url(remote: str) -> str:
    parsed = urllib.parse.urlsplit(remote)
    if not parsed.scheme or not parsed.hostname:
        return remote
    username = parsed.username if parsed.scheme.lower() == "ssh" else None
    userinfo = f"{urllib.parse.quote(username, safe='')}@" if username else ""
    host = parsed.hostname
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return urllib.parse.urlunsplit((parsed.scheme, f"{userinfo}{host}", parsed.path, "", ""))


def _sanitize_fetch_url(remote_url: str, repo_path: Path) -> tuple[str, str]:
    remote = remote_url.strip()
    normalized = normalize_remote_url(remote)
    if normalized:
        return _sanitize_network_url(remote), normalized

    local = Path(remote)
    if not local.is_absolute():
        local = repo_path / local
    try:
        resolved = local.resolve(strict=True)
    except OSError as err:
        raise ReplayError(f"repository remote is not usable for replay: {remote_url!r}") from err
    return str(resolved), resolved.as_uri().lower()


def _relative_session_path(path: str, session_dir: Path, label: str) -> str:
    try:
        relative = Path(path).resolve(strict=True).relative_to(session_dir.resolve(strict=True))
    except (OSError, ValueError) as err:
        raise ReplayError(f"{label} must be inside the captured session directory") from err
    return _safe_relative_path(relative.as_posix()).as_posix()


def _capture_hint_artifact(
    *,
    session_dir: Path,
    hint_path: str | None,
    hint_grant_dir: str | None,
) -> ReplayHintArtifact | None:
    if hint_path is None and hint_grant_dir is None:
        return None
    if not hint_path or not hint_grant_dir:
        raise ReplayError("replay hint path and grant directory must be captured together")
    return ReplayHintArtifact(
        recorded_path=hint_path,
        pointer_path=_relative_session_path(hint_path, session_dir, "hint path"),
        grant_dir=_relative_session_path(hint_grant_dir, session_dir, "hint grant directory"),
    )


def _sanitize_identity(identity: AdoIdentity, repo_path: Path) -> AdoIdentity:
    remote_url, _ = _sanitize_fetch_url(identity.remote_url, repo_path)
    return AdoIdentity(
        org=identity.org,
        project=identity.project,
        repo_name=identity.repo_name,
        remote_url=remote_url,
        host=identity.host,
        repository_id=identity.repository_id,
        project_id=identity.project_id,
    )


def capture_replay_context(
    *,
    repo_name: str,
    repo_path: Path,
    remote_url: str | None,
    mode: str,
    source_sha: str,
    base_sha: str,
    source_branch: str,
    base_branch: str,
    ado_identities: list[AdoIdentity],
    changed_files: list[str],
    session_header: str,
    session_dir: Path,
    hint_path: str | None,
    hint_grant_dir: str | None,
    capture_overlay: bool,
    portable_objects: bool = False,
    review_scope: ReviewScope | None = None,
    target_sha: str | None = None,
    progress: Callable[[str], None] | None = None,
    provider_identities: list[RepositoryIdentity] | None = None,
) -> ReplayContext:
    """Capture replay inputs before execution without changing review-diff semantics."""
    if not _SHA.fullmatch(source_sha) or not _SHA.fullmatch(base_sha):
        raise ReplayError("replay source/base revisions must be full commit SHAs")
    if capture_overlay:
        raise ReplayError(
            "dirty replay overlays are unsupported by the managed-snapshot schema; "
            "commit or remove local changes and run a full review"
        )
    if remote_url:
        fetch_url, normalized = _sanitize_fetch_url(remote_url, repo_path)
    else:
        fetch_url, normalized = "", f"local-bundle:{hashlib.sha256(repo_name.encode()).hexdigest()}"
    actual_head = _git_bytes(repo_path, ["rev-parse", "HEAD"]).decode("ascii").strip()
    if actual_head.lower() != source_sha.lower():
        raise ReplayError(
            f"workspace HEAD changed during capture: expected {source_sha}, found {actual_head}"
        )

    reviewed_paths = {_safe_relative_path(path).as_posix() for path in changed_files}
    object_bundle = None
    if portable_objects:
        required = tuple(
            dict.fromkeys(
                sha
                for sha in (
                    source_sha,
                    base_sha,
                    target_sha,
                    review_scope.comparison_base_sha if review_scope else None,
                )
                if sha
            )
        )
        object_bundle = _capture_object_bundle(repo_path, session_dir, required, progress)

    return ReplayContext(
        version=REPLAY_CONTEXT_VERSION,
        repository=ReplayRepository(repo_name, fetch_url, normalized),
        revision=ReplayRevision(mode, source_sha, base_sha, source_branch, base_branch, target_sha),
        ado_identities=tuple(_sanitize_identity(item, repo_path) for item in ado_identities),
        changed_files=tuple(sorted(reviewed_paths)),
        session_header=session_header,
        recorded_workspace_path=str(repo_path),
        hint_artifact=_capture_hint_artifact(
            session_dir=session_dir,
            hint_path=hint_path,
            hint_grant_dir=hint_grant_dir,
        ),
        provider_identities=tuple(provider_identities)
        if provider_identities is not None
        else tuple(
            _provider_identity(_sanitize_identity(item, repo_path)) for item in ado_identities
        ),
        review_scope=review_scope,
        object_bundle=object_bundle,
    )


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReplayError(f"{label} must be a JSON object")
    return value


def _string(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value):
        raise ReplayError(f"{label} must be a non-empty string")
    return value


def _integer(value: Any, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ReplayError(f"{label} must be a non-negative integer")
    return value


def replay_context_from_dict(payload: dict[str, Any]) -> ReplayContext:
    version = payload.get("version")
    producer_version = payload.get("producerVersion")
    if version != REPLAY_CONTEXT_VERSION:
        raise ReplayError(
            f"unsupported replay schema version {version!r} "
            f"(producer {producer_version or 'unknown'}); current supported version is "
            f"{REPLAY_CONTEXT_VERSION}. Run a full review to create a current managed snapshot."
        )
    if not isinstance(producer_version, str) or not producer_version:
        raise ReplayError("producerVersion must be a non-empty string")
    if payload.get("workspaceOverlay") is not None:
        raise ReplayError(
            "dirty replay overlays are unsupported by the managed-snapshot schema; "
            "run a full review from a clean committed branch"
        )
    if payload.get("gitPolicyVersion") != GIT_POLICY_VERSION:
        raise ReplayError("unsupported or missing replay Git policy version; run a full review")
    object_bundle = None
    raw_bundle = payload.get("objectBundle")
    if raw_bundle is not None:
        bundle = _object(raw_bundle, "objectBundle")
        bundle_path = _safe_relative_path(
            _string(bundle.get("path"), "objectBundle.path")
        ).as_posix()
        bundle_size = _integer(bundle.get("size"), "objectBundle.size")
        object_bundle = ReplayObjectBundle(
            path=bundle_path,
            size=bundle_size,
            sha256=_string(bundle.get("sha256"), "objectBundle.sha256"),
        )
    raw_identities = payload.get("providerIdentities")
    if not isinstance(raw_identities, list):
        raise ReplayError("providerIdentities must be an array")
    try:
        identities = tuple(RepositoryIdentity.from_dict(item) for item in raw_identities)
    except ValueError as err:
        raise ReplayError(f"invalid provider identity: {err}") from err
    for index, identity in enumerate(identities):
        remote_url = identity.extensions.get("remoteUrl")
        if isinstance(remote_url, str) and _sanitize_network_url(remote_url) != remote_url:
            raise ReplayError(
                f"providerIdentities[{index}].extensions.remoteUrl must not contain credentials"
            )
    repository = _object(payload.get("repository"), "repository")
    revision = _object(payload.get("revision"), "revision")
    source_sha = _string(revision.get("sourceSha"), "revision.sourceSha")
    base_sha = _string(revision.get("baseSha"), "revision.baseSha")
    if not _SHA.fullmatch(source_sha) or not _SHA.fullmatch(base_sha):
        raise ReplayError("revision source/base SHAs must be full hexadecimal commit IDs")
    target_sha = revision.get("targetSha")
    scope_raw = payload.get(REVIEW_SCOPE_KEY)
    try:
        if target_sha is not None:
            require_commit_id(target_sha)
        review_scope = ReviewScope.from_dict(scope_raw) if scope_raw is not None else None
        if review_scope is not None:
            review_scope.validate_snapshot(target_sha or base_sha, source_sha)
    except ValueError as err:
        raise ReplayError(f"invalid replay scope: {err}") from err
    changed = payload.get("changedFiles")
    if not isinstance(changed, list) or not all(isinstance(path, str) for path in changed):
        raise ReplayError("changedFiles must be an array of strings")
    changed_paths = tuple(_safe_relative_path(path).as_posix() for path in changed)
    fetch_url = _string(repository.get("fetchUrl"), "repository.fetchUrl", allow_empty=True)
    if fetch_url and _sanitize_network_url(fetch_url) != fetch_url:
        raise ReplayError("repository.fetchUrl must not contain credentials or query data")
    recorded_remote = _string(
        repository.get("normalizedRemoteUrl"), "repository.normalizedRemoteUrl"
    )
    if fetch_url:
        normalized_fetch = normalize_remote_url(fetch_url)
        if normalized_fetch is None:
            normalized_fetch = Path(fetch_url).expanduser().resolve(strict=False).as_uri().lower()
        if normalized_fetch != canonical_ado_identity(recorded_remote):
            raise ReplayError("repository fetch URL does not match its normalized remote identity")
    elif object_bundle is None:
        raise ReplayError("replay requires a fetch URL or a portable object bundle")
    else:
        normalized_fetch = recorded_remote
    hint_raw = payload.get("hintArtifact")
    hint_artifact = None
    if hint_raw is not None:
        hint = _object(hint_raw, "hintArtifact")
        hint_artifact = ReplayHintArtifact(
            recorded_path=_string(hint.get("recordedPath"), "hintArtifact.recordedPath"),
            pointer_path=_safe_relative_path(
                _string(hint.get("pointerPath"), "hintArtifact.pointerPath")
            ).as_posix(),
            grant_dir=_safe_relative_path(
                _string(hint.get("grantDir"), "hintArtifact.grantDir")
            ).as_posix(),
        )
    return ReplayContext(
        version=version,
        producer_version=producer_version,
        repository=ReplayRepository(
            name=_string(repository.get("name"), "repository.name"),
            fetch_url=fetch_url,
            normalized_remote_url=normalized_fetch,
        ),
        revision=ReplayRevision(
            mode=_string(revision.get("mode"), "revision.mode"),
            source_sha=source_sha,
            base_sha=base_sha,
            source_branch=_string(revision.get("sourceBranch"), "revision.sourceBranch"),
            base_branch=_string(revision.get("baseBranch"), "revision.baseBranch"),
            target_sha=target_sha,
        ),
        ado_identities=tuple(
            ado for identity in identities if (ado := _ado_identity(identity)) is not None
        ),
        changed_files=changed_paths,
        session_header=_string(payload.get("sessionHeader"), "sessionHeader", allow_empty=True),
        recorded_workspace_path=_string(payload.get("workspacePath"), "workspacePath"),
        hint_artifact=hint_artifact,
        provider_identities=identities,
        review_scope=review_scope,
        object_bundle=object_bundle,
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise ReplayError(f"cannot read {path}: {err}") from err
    return _object(value, str(path))


def load_replay_session(path: str | Path) -> ReplaySession:
    source = Path(path).expanduser().resolve()
    if not source.is_dir():
        raise ReplayError(
            "--input-from requires a complete session directory, not an artifact file"
        )
    missing = [name for name in REQUIRED_SESSION_FILES if not (source / name).is_file()]
    if missing:
        raise ReplayError(
            f"incomplete replay session {source}: missing {', '.join(sorted(missing))}"
        )
    context = replay_context_from_dict(_read_json(source / REPLAY_CONTEXT_FILE))
    payloads = _read_json(source / "source-payloads.json")
    if not all(isinstance(key, str) and isinstance(value, str) for key, value in payloads.items()):
        raise ReplayError("source-payloads.json must map source-node names to strings")
    configuration = _read_json(source / "configuration.json")
    if context.review_scope is not None:
        _verify_saved_scope(context, _read_json(source / "trace.json"), payloads)
    graph_sha = configuration.get("graphConfigSha")
    return ReplaySession(
        session_dir=source,
        context=context,
        source_payloads=dict(payloads),
        graph_config_sha=graph_sha if isinstance(graph_sha, str) else None,
    )


def _verify_saved_scope(
    context: ReplayContext, trace: dict[str, Any], payloads: dict[str, str]
) -> None:
    subject = _object(trace.get("subject"), "trace.subject")
    if subject.get("provider") == "github" or any(
        str(identity.provider) == "github" for identity in context.provider_identities
    ):
        try:
            pr = identify_change_request(subject.get("prUrl", ""))
            recorded = RepositoryIdentity.from_dict(subject.get("providerRepository"))
        except ValueError as err:
            raise ReplayError("invalid saved PR provider provenance") from err
        if (
            str(pr.repository.provider) != "github"
            or subject.get("provider") != "github"
            or subject.get("mode") != "pr"
            or context.revision.mode != "pr"
            or recorded != pr.repository
            or context.provider_identities != (recorded,)
            or subject.get("prId") != int(pr.locator)
            or not isinstance(subject.get("remoteUrl"), str)
            or normalize_remote_url(subject.get("remoteUrl", ""))
            != context.repository.normalized_remote_url
            or normalize_remote_url(recorded.canonical_url or "")
            != context.repository.normalized_remote_url
        ):
            raise ReplayError("saved GitHub PR and replay provider identity disagree")
    scope = context.review_scope
    assert scope is not None
    if subject.get(REVIEW_SCOPE_KEY) != scope.to_dict():
        raise ReplayError("saved trace and replay scope disagree")
    for key, value in (
        ("sourceSha", context.revision.source_sha),
        ("baseSha", context.revision.base_sha),
        ("targetSha", context.revision.target_sha),
        ("diffCommand", f"git diff -M {scope.diff_range(context.revision.source_sha)}"),
    ):
        if subject.get(key) != value:
            raise ReplayError(f"saved trace and replay {key} disagree")
    if trace.get(REVIEW_INPUT_SHA_KEY) != review_input_sha(payloads):
        raise ReplayError("saved review corpus fingerprint is missing or changed")


def _verify_commit(repo: Path, sha: str, label: str) -> None:
    result = run_git(["cat-file", "-e", f"{sha}^{{commit}}"], str(repo), check=False)
    if result.ok:
        return
    raise ReplayError(f"recorded {label} commit is unavailable: {sha}")


def _session_artifact(session_dir: Path, relative: str, label: str) -> Path:
    root = session_dir.resolve(strict=True)
    candidate = root.joinpath(*_safe_relative_path(relative).parts)
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, ValueError) as err:
        raise ReplayError(f"{label} is missing or escapes the replay session") from err
    current = root
    for part in _safe_relative_path(relative).parts:
        current /= part
        if current.is_symlink():
            raise ReplayError(f"{label} crosses a symlink")
    return resolved


def _replace_recorded_path(header: str, recorded: str, restored: str, label: str) -> str:
    encoded_recorded = json.dumps(recorded, ensure_ascii=False)
    encoded_restored = json.dumps(restored, ensure_ascii=False)
    if encoded_recorded in header:
        return header.replace(encoded_recorded, encoded_restored)
    if recorded in header:
        return header.replace(recorded, restored)
    raise ReplayError(f"saved session header does not contain its recorded {label}")


def materialize_replay_access(
    session: ReplaySession,
    workspace_path: Path,
) -> tuple[str, tuple[str, ...]]:
    """Remap path-bearing prompt context to the restored workspace/session."""
    context = session.context
    header = _replace_recorded_path(
        context.session_header,
        context.recorded_workspace_path,
        str(workspace_path),
        "workspace path",
    )
    hint = context.hint_artifact
    if hint is None:
        return header, ()
    pointer = _session_artifact(session.session_dir, hint.pointer_path, "saved hint path")
    grant = _session_artifact(session.session_dir, hint.grant_dir, "saved hint grant directory")
    if not grant.is_dir():
        raise ReplayError("saved hint grant path is not a directory")
    header = _replace_recorded_path(header, hint.recorded_path, str(pointer), "hint path")
    return header, (str(grant),)


def restore_replay_session(
    input_from: str | Path,
    *,
    settings: WorkspaceSettings,
    progress: Callable[[str], None] | None = None,
) -> RestoredReplay:
    session = load_replay_session(input_from)
    context = session.context
    workspace = None
    try:
        bundle_path = None
        if context.object_bundle is not None:
            _report_progress(
                progress,
                f"[1/3] Verifying saved replay bundle ({_bundle_size(context.object_bundle.size)})",
            )
            bundle_path = _session_artifact(
                session.session_dir, context.object_bundle.path, "saved object bundle"
            )
            if bundle_path.stat().st_size != context.object_bundle.size:
                raise ReplayError("saved object bundle size mismatch")
            if _bundle_sha256(bundle_path) != context.object_bundle.sha256:
                raise ReplayError("saved object bundle sha256 mismatch")
        additional_commits = tuple(
            sha
            for sha in (
                context.revision.target_sha,
                context.review_scope.comparison_base_sha if context.review_scope else None,
            )
            if sha is not None
        )
        if bundle_path is not None:
            _report_progress(progress, "[2/3] Restoring workspace from replay bundle")
            cache_identity = hashlib.sha256(
                (
                    "replay:"
                    + context.repository.normalized_remote_url
                    + ":"
                    + str(bundle_path.resolve())
                ).encode("utf-8")
            ).hexdigest()
            try:
                workspace = build_bundle_workspace(
                    bundle_path=bundle_path,
                    cache_identity=cache_identity,
                    display_name=context.repository.name,
                    source_sha=context.revision.source_sha,
                    base_sha=context.revision.base_sha,
                    target_ref=context.revision.base_branch,
                    additional_commit_shas=additional_commits,
                    settings=settings,
                )
            except (CloneError, WorkspaceError, WorktreeError):
                if not context.repository.fetch_url:
                    raise
                workspace = None
        if workspace is None:
            _report_progress(progress, "Syncing repository cache for recorded commits")
            workspace = _build_remote_replay_workspace(
                context,
                additional_commits=additional_commits,
                settings=settings,
            )
        _verify_commit(workspace.path, context.revision.source_sha, "source")
        _verify_commit(workspace.path, context.revision.base_sha, "base")
        if context.review_scope is not None:
            _verify_commit(
                workspace.path, context.review_scope.comparison_base_sha, "comparison base"
            )
        if context.revision.target_sha is not None:
            _verify_commit(workspace.path, context.revision.target_sha, "target")
        _report_progress(progress, "[3/3] Replay workspace ready")
        return RestoredReplay(session=session, workspace=workspace)
    except (CloneError, WorkspaceError, WorktreeError) as err:
        if workspace is not None:
            workspace.cleanup()
        raise ReplayError(f"recorded replay workspace cannot be restored: {err}") from err
    except Exception:
        if workspace is not None:
            workspace.cleanup()
        raise


def _replay_remote_identity(context: ReplayContext) -> RepositoryIdentity:
    normalized = context.repository.normalized_remote_url
    matches = []
    for identity in context.provider_identities:
        candidates = (
            identity.canonical_url,
            identity.extensions.get("remoteUrl"),
        )
        if any(
            isinstance(value, str) and normalize_remote_url(value) == normalized
            for value in candidates
        ):
            matches.append(identity)
    if len(matches) != 1:
        raise ReplayError("remote replay fallback requires one matching recorded provider identity")
    return matches[0]


def _build_remote_replay_workspace(
    context: ReplayContext,
    *,
    additional_commits: tuple[str, ...],
    settings: WorkspaceSettings,
):
    identity = _replay_remote_identity(context)
    provider = get_provider(str(identity.provider))
    parsed = provider.parse_repository(context.repository.fetch_url)
    if parsed is None or parsed.locator != identity.locator or parsed.canonical_url is None:
        raise ReplayError("recorded replay repository URL does not match its provider identity")
    return build_review_workspace(
        WorkspaceRequest(
            mode="remote",
            remote_url=parsed.canonical_url,
            repository=parsed,
            authorization_resolver=get_git_authorization_resolver(str(identity.provider)),
            source_sha=context.revision.source_sha,
            base_sha=context.revision.base_sha,
            target_ref=context.revision.base_branch,
            additional_commit_shas=additional_commits,
        ),
        settings=settings,
    )
