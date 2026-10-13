from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import roundtable.inputs.replay as replay_module
from roundtable.inputs import (
    ReplayError,
    ReplaySession,
    capture_replay_context,
    load_replay_session,
    materialize_replay_access,
    restore_replay_session,
)
from roundtable.inputs.ado_identity import AdoIdentity
from roundtable.inputs.replay import replay_context_from_dict
from roundtable.settings import WorkspaceSettings


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, check=True)
    return result.stdout.decode().strip()


def _repository(tmp_path: Path) -> tuple[Path, str, str]:
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "--bare")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "core.autocrlf", "false")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-b", "feature")
    (repo / "tracked.txt").write_text("committed\n", encoding="utf-8")
    _git(repo, "commit", "-am", "source")
    source = _git(repo, "rev-parse", "HEAD")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "origin", "main", "feature")
    return repo, base, source


def _identity() -> AdoIdentity:
    return AdoIdentity(
        org="org",
        project="project",
        repo_name="repo",
        remote_url="https://dev.azure.com/org/project/_git/repo",
        host="dev.azure.com",
        repository_id="repository-guid",
        project_id="project-guid",
    )


def _capture(
    repo: Path,
    base: str,
    source: str,
    *,
    overlay: bool = True,
    mode: str = "branch",
    changed_files: list[str] | None = None,
    **caps,
):
    session_dir = repo.parent / "capture-session"
    session_dir.mkdir(exist_ok=True)
    return capture_replay_context(
        repo_name="repo",
        repo_path=repo,
        remote_url=_git(repo, "remote", "get-url", "origin"),
        mode=mode,
        source_sha=source,
        base_sha=base,
        source_branch="feature",
        base_branch="main",
        ado_identities=[_identity()],
        changed_files=changed_files or ["tracked.txt"],
        session_header=f'workspace_path: "{repo}"\n',
        session_dir=session_dir,
        hint_path=None,
        hint_grant_dir=None,
        capture_overlay=overlay,
        **caps,
    )


def _session(tmp_path: Path, context, payloads: dict[str, str] | None = None) -> Path:
    session = tmp_path / "session"
    session.mkdir()
    (session / "replay-context.json").write_text(
        json.dumps(context.to_dict()),
        encoding="utf-8",
    )
    (session / "source-payloads.json").write_text(
        json.dumps(payloads or {"ReviewDiff": "recorded diff\r\n", "GitHistory": "history\n"}),
        encoding="utf-8",
    )
    (session / "configuration.json").write_text(
        json.dumps({"graphConfigSha": "recorded"}),
        encoding="utf-8",
    )
    (session / "trace.json").write_text("{}", encoding="utf-8")
    if context.object_bundle is not None:
        source = tmp_path / "capture-session" / context.object_bundle.path
        if source.is_file():
            shutil.copy2(source, session / context.object_bundle.path)
    return session


def _settings(tmp_path: Path) -> WorkspaceSettings:
    return WorkspaceSettings(
        clone_cache_dir=str(tmp_path / "cache"),
        clone_cache_max_gb=1,
        clone_cache_ttl_days=1,
    )


@pytest.mark.parametrize("mode", ["branch", "pr"])
def test_clean_replay_restores_detached_commit_payloads_and_identity(tmp_path, mode) -> None:
    repo, base, source = _repository(tmp_path)
    context = _capture(repo, base, source, overlay=False, mode=mode, portable_objects=True)
    session = _session(tmp_path, context)

    restored = restore_replay_session(
        session,
        settings=_settings(tmp_path),
    )

    assert _git(restored.workspace.path, "rev-parse", "HEAD") == source
    assert _git(restored.workspace.path, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert restored.session.source_payloads == {
        "ReviewDiff": "recorded diff\r\n",
        "GitHistory": "history\n",
    }
    assert restored.session.context.ado_identities == (_identity(),)
    path = restored.workspace.path
    restored.workspace.cleanup()
    assert not path.exists()


def test_capture_rejects_dirty_overlay_mode_with_full_review_guidance(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    with pytest.raises(ReplayError, match="run a full review"):
        _capture(repo, base, source, overlay=True)


@pytest.mark.parametrize("artifact_version", [None, 1, 2, 4])
def test_replay_rejects_every_noncurrent_schema_with_precise_guidance(
    tmp_path, artifact_version
) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(repo, base, source, overlay=False).to_dict()
    raw["version"] = artifact_version
    raw["producerVersion"] = "4.7.0"

    with pytest.raises(ReplayError) as error:
        replay_context_from_dict(raw)
    message = str(error.value)
    assert repr(artifact_version) in message
    assert "current supported version is 3" in message
    assert "producer 4.7.0" in message
    assert "full review" in message


def test_current_schema_rejects_dirty_overlay_payload(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(repo, base, source, overlay=False).to_dict()
    raw["workspaceOverlay"] = {"trackedPatch": {}}

    with pytest.raises(ReplayError, match="full review"):
        replay_context_from_dict(raw)


def test_session_loader_rejects_prior_schema_before_workspace_restore(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    context = _capture(repo, base, source, overlay=False)
    session = _session(tmp_path, context)
    raw = context.to_dict()
    raw["version"] = 2
    raw["producerVersion"] = "4.7.0"
    (session / "replay-context.json").write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(
        ReplayError, match=r"version 2.*current supported version is 3.*full review"
    ):
        load_replay_session(session)


def test_capture_sanitizes_credentials_and_preserves_ssh_username(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    _git(
        repo,
        "remote",
        "set-url",
        "origin",
        "https://user:secret@dev.azure.com/org/project/_git/repo?token=secret",
    )
    identity = AdoIdentity(
        org="org",
        project="project",
        repo_name="repo",
        remote_url="https://user:secret@dev.azure.com/org/project/_git/repo?token=secret",
        host="dev.azure.com",
    )
    context = capture_replay_context(
        repo_name="repo",
        repo_path=repo,
        remote_url=_git(repo, "remote", "get-url", "origin"),
        mode="branch",
        source_sha=source,
        base_sha=base,
        source_branch="feature",
        base_branch="main",
        ado_identities=[identity],
        changed_files=["tracked.txt"],
        session_header=f'workspace_path: "{repo}"\n',
        session_dir=repo.parent / "capture-session",
        hint_path=None,
        hint_grant_dir=None,
        capture_overlay=False,
    )

    assert context.repository.fetch_url == "https://dev.azure.com/org/project/_git/repo"
    assert context.ado_identities[0].remote_url == "https://dev.azure.com/org/project/_git/repo"

    _git(
        repo,
        "remote",
        "set-url",
        "origin",
        "ssh://git@ssh.dev.azure.com/v3/org/project/repo",
    )
    ssh_context = _capture(repo, base, source, overlay=False)
    assert ssh_context.repository.fetch_url.startswith("ssh://git@ssh.dev.azure.com/")


def test_replay_contract_rejects_credential_bearing_identity_url(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(repo, base, source, overlay=False).to_dict()
    raw["providerIdentities"][0]["extensions"]["remoteUrl"] = (
        "https://user:secret@dev.azure.com/org/project/_git/repo"
    )

    with pytest.raises(ReplayError, match="must not contain credentials"):
        replay_context_from_dict(raw)


def test_replay_contract_accepts_equivalent_ado_remote_identity(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(repo, base, source, overlay=False).to_dict()
    raw["repository"]["fetchUrl"] = "https://dev.azure.com/contoso/ExampleProject/_git/ExampleRepo"
    raw["repository"]["normalizedRemoteUrl"] = (
        "contoso.visualstudio.com/contoso/exampleproject/examplerepo"
    )

    context = replay_context_from_dict(raw)

    assert context.repository.normalized_remote_url == (
        "dev.azure.com/contoso/exampleproject/examplerepo"
    )


def test_replay_contract_rejects_an_identity_key_for_another_repo(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(repo, base, source, overlay=False).to_dict()
    raw["repository"]["fetchUrl"] = "https://dev.azure.com/contoso/ExampleProject/_git/ExampleRepo"
    raw["repository"]["normalizedRemoteUrl"] = (
        "contoso.visualstudio.com/contoso/exampleproject/other"
    )

    with pytest.raises(ReplayError, match="normalized remote identity"):
        replay_context_from_dict(raw)


def test_replay_remaps_workspace_and_saved_hint_paths(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)

    session_dir = repo.parent / "capture-session"
    grant_dir = session_dir / "hints"
    pointer = grant_dir / "hint.txt"
    grant_dir.mkdir(parents=True)
    pointer.write_text("hint", encoding="utf-8")
    header = f'workspace_path: "{repo}"\nHint: `{pointer}`\n'
    context = capture_replay_context(
        repo_name="repo",
        repo_path=repo,
        remote_url=_git(repo, "remote", "get-url", "origin"),
        mode="branch",
        source_sha=source,
        base_sha=base,
        source_branch="feature",
        base_branch="main",
        ado_identities=[_identity()],
        changed_files=["tracked.txt"],
        session_header=header,
        session_dir=session_dir,
        hint_path=str(pointer),
        hint_grant_dir=str(grant_dir),
        capture_overlay=False,
    )
    replay = ReplaySession(session_dir, context, {"ReviewDiff": "diff"}, None)
    restored_workspace = tmp_path / "restored-workspace"
    restored_workspace.mkdir()

    remapped, grants = materialize_replay_access(replay, restored_workspace)

    assert str(restored_workspace) in remapped
    assert str(repo) not in remapped
    assert str(pointer) in remapped
    assert grants == (str(grant_dir),)


def test_restore_fails_for_missing_recorded_commit_and_cleans_workspace(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(repo, base, source, overlay=False, portable_objects=True).to_dict()
    raw["revision"]["baseSha"] = "f" * 40
    context = replay_context_from_dict(raw)
    session = _session(tmp_path, context)

    with pytest.raises(ReplayError):
        restore_replay_session(
            session,
            settings=_settings(tmp_path),
        )


def test_remote_replay_fallback_uses_provider_remote_mode(tmp_path, monkeypatch) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(repo, base, source, overlay=False).to_dict()
    raw["repository"]["fetchUrl"] = "https://dev.azure.com/org/project/_git/repo"
    raw["repository"]["normalizedRemoteUrl"] = "dev.azure.com/org/project/repo"
    context = replay_context_from_dict(raw)
    session = _session(tmp_path, context)
    captured = {}

    def build(request, **_kwargs):
        captured["request"] = request
        return type(
            "Workspace",
            (),
            {"path": repo, "cleanup": lambda self: None},
        )()

    monkeypatch.setattr(replay_module, "build_review_workspace", build)

    restored = restore_replay_session(session, settings=_settings(tmp_path))

    assert captured["request"].mode == "remote"
    assert captured["request"].repo_path is None
    assert captured["request"].remote_url == "https://dev.azure.com/org/project/_git/repo"
    assert callable(captured["request"].authorization_resolver)
    restored.workspace.cleanup()


def test_remote_replay_sync_failure_is_reported_without_bundle(tmp_path, monkeypatch) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(repo, base, source, overlay=False).to_dict()
    raw["repository"]["fetchUrl"] = "https://dev.azure.com/org/project/_git/repo"
    raw["repository"]["normalizedRemoteUrl"] = "dev.azure.com/org/project/repo"
    session = _session(tmp_path, replay_context_from_dict(raw))
    monkeypatch.setattr(
        replay_module,
        "build_review_workspace",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            replay_module.CloneError("could not clone after mandatory sync")
        ),
    )

    with pytest.raises(ReplayError, match="could not clone after mandatory sync"):
        restore_replay_session(
            session,
            settings=_settings(tmp_path),
        )


def test_unusable_valid_bundle_falls_back_to_recorded_provider_remote(
    tmp_path, monkeypatch
) -> None:
    repo, base, source = _repository(tmp_path)
    raw = _capture(
        repo,
        base,
        source,
        overlay=False,
        portable_objects=True,
    ).to_dict()
    raw["repository"]["fetchUrl"] = "https://dev.azure.com/org/project/_git/repo"
    raw["repository"]["normalizedRemoteUrl"] = "dev.azure.com/org/project/repo"
    context = replay_context_from_dict(raw)
    session = _session(tmp_path, context)
    calls: list[str] = []
    monkeypatch.setattr(
        replay_module,
        "build_bundle_workspace",
        lambda **_kwargs: (_ for _ in ()).throw(
            replay_module.CloneError("bundle cannot be imported")
        ),
    )

    def build_remote(request, **_kwargs):
        calls.append(request.mode)
        return type(
            "Workspace",
            (),
            {"path": repo, "cleanup": lambda self: None},
        )()

    monkeypatch.setattr(replay_module, "build_review_workspace", build_remote)

    restored = restore_replay_session(session, settings=_settings(tmp_path))

    assert calls == ["remote"]
    restored.workspace.cleanup()


def test_loader_preserves_source_payload_string_meaning(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    payloads = {"ReviewDiff": "a\r\nb\u0000", "GitHistory": "Ω\n"}
    session = _session(tmp_path, _capture(repo, base, source, overlay=False), payloads)

    assert load_replay_session(session).source_payloads == payloads


def test_local_only_replay_restores_from_hashed_bundle_without_donor(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    session = tmp_path / "portable-session"
    session.mkdir()
    context = capture_replay_context(
        repo_name="repo",
        repo_path=repo,
        remote_url=None,
        mode="branch",
        source_sha=source,
        base_sha=base,
        source_branch="feature",
        base_branch="main",
        ado_identities=[],
        changed_files=["tracked.txt"],
        session_header=f'workspace_path: "{repo}"\n',
        session_dir=session,
        hint_path=None,
        hint_grant_dir=None,
        capture_overlay=False,
        portable_objects=True,
    )
    assert context.object_bundle is not None
    (session / "replay-context.json").write_text(json.dumps(context.to_dict()), encoding="utf-8")
    (session / "source-payloads.json").write_text(
        json.dumps({"ReviewDiff": "portable"}), encoding="utf-8"
    )
    (session / "configuration.json").write_text("{}", encoding="utf-8")
    (session / "trace.json").write_text("{}", encoding="utf-8")

    def force_remove(function, path, _error):
        os.chmod(path, 0o700)
        function(path)

    shutil.rmtree(repo, onexc=force_remove)
    shutil.rmtree(tmp_path / "remote.git", onexc=force_remove)

    restored = restore_replay_session(
        session,
        settings=_settings(tmp_path),
    )
    try:
        assert _git(restored.workspace.path, "rev-parse", "HEAD") == source
        assert (restored.workspace.path / "tracked.txt").read_text(encoding="utf-8") == (
            "committed\n"
        )
    finally:
        restored.workspace.cleanup()


def test_local_only_replay_rejects_corrupt_bundle(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    context = _capture(
        repo,
        base,
        source,
        overlay=False,
        portable_objects=True,
    )
    session = _session(tmp_path, context)
    source_bundle = repo.parent / "capture-session" / "replay-objects.bundle"
    destination_bundle = session / "replay-objects.bundle"
    shutil.copy2(source_bundle, destination_bundle)
    destination_bundle.write_bytes(destination_bundle.read_bytes() + b"corrupt")

    with pytest.raises(ReplayError, match="size mismatch"):
        restore_replay_session(
            session,
            settings=_settings(tmp_path),
        )


def test_capture_and_restore_stream_bundle_above_former_size_limit(tmp_path, monkeypatch) -> None:
    repo, base, source = _repository(tmp_path)
    bundle_size = 256 * 1024 * 1024 + 1
    run_git = replay_module.run_git
    expected_hash = hashlib.sha256()
    chunk = bytes(1024 * 1024)
    for _ in range(256):
        expected_hash.update(chunk)
    expected_hash.update(b"\0")

    def create_large_bundle(args, cwd, **kwargs):
        if args[:2] == ["bundle", "create"]:
            assert kwargs["timeout"] is None
            with Path(args[2]).open("wb") as stream:
                stream.truncate(bundle_size)
            return None
        return run_git(args, cwd, **kwargs)

    def reject_whole_file_read(_path):
        pytest.fail("replay bundles must not be loaded wholly into memory")

    monkeypatch.setattr(replay_module, "run_git", create_large_bundle)
    monkeypatch.setattr(Path, "read_bytes", reject_whole_file_read)
    progress = []
    context = _capture(
        repo, base, source, overlay=False, portable_objects=True, progress=progress.append
    )
    assert progress == [
        "[1/3] Packing Git history (large repos may take minutes)",
        "[2/3] Verifying replay bundle (256.0 MiB)",
        "[3/3] Replay bundle ready (256.0 MiB)",
    ]
    assert context.object_bundle is not None
    assert context.object_bundle.size == bundle_size
    assert context.object_bundle.sha256 == expected_hash.hexdigest()
    session = _session(tmp_path, context)
    imported = []

    def build_bundle(**kwargs):
        imported.append(kwargs["bundle_path"])
        return type("Workspace", (), {"path": repo, "cleanup": lambda self: None})()

    monkeypatch.setattr(replay_module, "build_bundle_workspace", build_bundle)
    progress.clear()
    restored = restore_replay_session(
        session, settings=_settings(tmp_path), progress=progress.append
    )
    assert progress == [
        "[1/3] Verifying saved replay bundle (256.0 MiB)",
        "[2/3] Restoring workspace from replay bundle",
        "[3/3] Replay workspace ready",
    ]
    assert imported == [session / "replay-objects.bundle"]
    assert restored.session.context.object_bundle == context.object_bundle
    restored.workspace.cleanup()


def test_portable_bundle_preserves_reachable_history_and_unchanged_files(tmp_path) -> None:
    repo, base, source = _repository(tmp_path)
    _git(repo, "checkout", "main")
    (repo / "unchanged.txt").write_text("context outside the diff\n", encoding="utf-8")
    _git(repo, "add", "unchanged.txt")
    _git(repo, "commit", "-m", "target context")
    target = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "feature")
    context = _capture(repo, base, source, overlay=False, portable_objects=True, target_sha=target)
    session = _session(tmp_path, context)
    restored = restore_replay_session(session, settings=_settings(tmp_path))
    try:
        assert _git(restored.workspace.path, "rev-parse", "HEAD") == source
        assert _git(restored.workspace.path, "rev-parse", "HEAD^") == base
        assert _git(restored.workspace.path, "show", f"{base}:tracked.txt") == "base"
        assert _git(restored.workspace.path, "show", f"{target}:unchanged.txt") == (
            "context outside the diff"
        )
        assert _git(restored.workspace.path, "diff", base, source) == (
            _git(repo, "diff", base, source)
        )
    finally:
        restored.workspace.cleanup()


def test_replay_rejects_same_size_bundle_tampering_before_import(tmp_path, monkeypatch) -> None:
    repo, base, source = _repository(tmp_path)
    context = _capture(repo, base, source, overlay=False, portable_objects=True)
    session = _session(tmp_path, context)
    bundle_path = session / "replay-objects.bundle"
    with bundle_path.open("r+b") as stream:
        stream.seek(-1, os.SEEK_END)
        original = stream.read(1)
        stream.seek(-1, os.SEEK_END)
        stream.write(bytes([original[0] ^ 1]))

    def reject_import(**_kwargs):
        pytest.fail("corrupt bundles must be rejected before workspace acquisition")

    monkeypatch.setattr(replay_module, "build_bundle_workspace", reject_import)
    monkeypatch.setattr(replay_module, "build_review_workspace", reject_import)
    with pytest.raises(ReplayError, match="sha256 mismatch"):
        restore_replay_session(session, settings=_settings(tmp_path))


def test_capture_cleans_bundle_and_refs_when_fingerprinting_fails(tmp_path, monkeypatch) -> None:
    repo, base, source = _repository(tmp_path)

    def fail_hash(_path):
        raise OSError("cannot read bundle")

    monkeypatch.setattr(replay_module, "_bundle_sha256", fail_hash)
    with pytest.raises(OSError, match="cannot read bundle"):
        _capture(repo, base, source, overlay=False, portable_objects=True)

    assert not (repo.parent / "capture-session" / "replay-objects.bundle").exists()
    assert _git(repo, "for-each-ref", "refs/roundtable/replay/") == ""


def test_capture_cleans_partial_bundle_and_own_refs_on_interruption(tmp_path, monkeypatch) -> None:
    repo, base, source = _repository(tmp_path)
    existing_ref = "refs/roundtable/replay/another-session/0"
    _git(repo, "update-ref", existing_ref, base)
    run_git = replay_module.run_git

    def interrupt_bundle(args, cwd, **kwargs):
        if args[:2] == ["bundle", "create"]:
            Path(args[2]).write_bytes(b"partial bundle")
            raise KeyboardInterrupt
        return run_git(args, cwd, **kwargs)

    monkeypatch.setattr(replay_module, "run_git", interrupt_bundle)
    with pytest.raises(KeyboardInterrupt):
        _capture(repo, base, source, overlay=False, portable_objects=True)
    assert not (repo.parent / "capture-session" / "replay-objects.bundle").exists()
    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/roundtable/replay/") == (
        existing_ref
    )
    assert _git(repo, "rev-parse", existing_ref) == base
