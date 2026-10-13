"""Local snapshots do not compose provider-specific MCP capabilities."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from roundtable import cli
from roundtable.mcp.registry import resolve_mcp_config


@pytest.fixture
def _stub_local(monkeypatch):
    """Stub base-branch resolution + git-context gathering for local mode."""
    monkeypatch.setattr(cli, "_resolve_verify_base", lambda *a, **k: "origin/main")
    monkeypatch.setattr(cli, "resolve_target_ref", lambda *a, **k: "origin/main")
    monkeypatch.setattr(cli, "run_git", lambda *a, **k: SimpleNamespace(stdout="a" * 40))
    monkeypatch.setattr(
        cli,
        "gather_review_context",
        lambda opts: SimpleNamespace(
            git_context="=== Repository: R ===\n-- Diff --\ndiff --git a/x b/x\n",
            metadata=SimpleNamespace(
                snapshot_sha="a" * 40,
                base_sha="b" * 40,
                diff_command=f"git diff -M {'a' * 40}...{'a' * 40}",
            ),
            changed_files=["x"],
        ),
    )


def _repo(remote_url):
    return SimpleNamespace(
        name="ExampleRepo",
        branch="feat",
        remote_url=remote_url,
    )


def _args(**kw):
    base = {"pr": None, "base_branch": None}
    base.update(kw)
    return SimpleNamespace(**base)


def _workspace():
    """A managed review snapshot at Path('.')."""
    return SimpleNamespace(path=cli.Path("."), mode="managed-snapshot")


@pytest.mark.parametrize(
    "remote_url",
    (
        None,
        "https://dev.azure.com/contoso/ExampleProject/_git/ExampleRepo",
        "https://github.com/example/repo.git",
    ),
)
def test_local_review_never_resolves_provider_identity(monkeypatch, _stub_local, remote_url):
    monkeypatch.setattr(
        cli,
        "resolve_ado_identities",
        lambda **_kwargs: pytest.fail("local mode must not select or contact a provider"),
    )
    _, header, mcp_ctx, _inj, changed_files, identities, _subject = cli._build_review_context(
        _args(), _repo(remote_url), _workspace()
    )

    assert changed_files == ["x"]
    assert header.startswith("## Change Under Review")
    assert "## ADO Repository Identity" not in header
    assert identities == []
    assert mcp_ctx.ado_org is None
    assert resolve_mcp_config(["ado-work-items"], mcp_ctx) is None
