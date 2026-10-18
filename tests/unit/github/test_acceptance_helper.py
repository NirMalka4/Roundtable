from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from roundtable import cli
from roundtable.bundle import ENV_VAR, resolve_bundle, set_config_root
from roundtable.delivery import (
    PublicationTarget,
    PublishOptions,
    PublishRequest,
    RetractRequest,
    UnpublishOptions,
    get_projector,
    session_results_from_trace,
)
from roundtable.github import GitHubProvider
from roundtable.github.publisher import GitHubPublisher
from roundtable.graph import get_configuration
from roundtable.inputs import load_replay_session
from scripts.github_acceptance_session import main
from tests.unit.inputs.test_replay import _git, _repository

from .conftest import PR_URL, TARGET_REF_PATH


@pytest.mark.parametrize("advanced_target", [False, True])
def test_opt_in_helper_produces_completed_honest_mock_session_through_real_gates(
    tmp_path,
    monkeypatch,
    client,
    advanced_target,
):
    from roundtable.github import parse_change_request

    repo, original_base, source = _repository(tmp_path)
    base = original_base
    if advanced_target:
        _git(repo, "checkout", "main")
        (repo / "unrelated.txt").write_text("Target-only change.\n", encoding="utf-8")
        _git(repo, "add", "unrelated.txt")
        _git(repo, "commit", "-m", "advance only target")
        base = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "feature")
    pr = parse_change_request(PR_URL)
    artifacts = tmp_path / "artifacts"
    workspace = SimpleNamespace(
        path=repo,
        mode="managed-snapshot",
        source_sha=source,
        base_sha=base,
        cleanup=lambda: None,
        target=SimpleNamespace(
            repository=SimpleNamespace(cache_key="synthetic-provider-key"),
            acquisition=SimpleNamespace(
                provenance=SimpleNamespace(value="provider_verified_remote")
            ),
        ),
    )
    client.metadata["head"]["sha"] = source
    client.metadata["base"]["sha"] = original_base
    client.refs[TARGET_REF_PATH]["object"]["sha"] = base
    client.files[0]["filename"] = "tracked.txt"
    client.comparison = {
        "base_commit": {"sha": base},
        "merge_base_commit": {"sha": original_base},
        "commits": [{"sha": source}],
        "files": client.files,
    }
    monkeypatch.setattr(cli, "_startup_update_eligible", lambda _: False)
    monkeypatch.setattr(cli, "migrate_legacy_home_dir", lambda: None)
    monkeypatch.setattr(
        cli,
        "_resolve_review_target",
        lambda *_: cli._ReviewTarget(
            workspace,
            SimpleNamespace(
                name="ExampleRepo", branch=None, remote_url=pr.repository.canonical_url
            ),
            pr,
            GitHubProvider(client).fetch_metadata(pr),
            "mock-fixture",
            artifacts,
            "mock-acceptance-session",
        ),
    )
    monkeypatch.setattr(
        cli,
        "_chained_publish",
        lambda *_: (_ for _ in ()).throw(AssertionError("helper must never publish")),
    )
    try:
        code = main(["--pr", PR_URL, "--artifacts-dir", str(artifacts), "--path", "tracked.txt"])
        assert code == 0
        session = artifacts / "mock-acceptance-session"
        trace = json.loads((session / "trace.json").read_text(encoding="utf-8"))
        assert trace["reviewComplete"] is True
        assert all(agent["valid"] is True for agent in trace["agents"])
        assert trace["reviewSettings"]["backendName"] == "mock"
        assert trace["subject"]["sourceSha"] == source and trace["subject"]["targetSha"] == base
        assert trace["subject"]["baseSha"] == base
        assert trace["subject"]["reviewScope"] == {
            "kind": "full",
            "comparison": "three-dot",
            "comparisonBaseSha": base,
            "effectiveBaseSha": original_base,
            "parentRunId": None,
        }
        assert client.metadata["base"]["sha"] == original_base
        assert trace["subject"]["provider"] == "github"
        assert load_replay_session(session).context.provider_identities == (pr.repository,)
        plan = get_projector(get_configuration().projector).project(
            session_results_from_trace(str(session)),
            session_dir_path=str(session),
        )
        assert plan.abort_reason is None
        assert len(plan.all_findings) == 4
        assert sorted((f.start_line, f.end_line, f.severity) for f in plan.all_findings) == [
            (4, 4, "high"),
            (5, 5, "low"),
            (9, 10, "medium"),
            (100000, 100000, "high"),
        ]
        assert all(f.file_path == "tracked.txt" for f in plan.all_findings)
        publisher = GitHubPublisher(client)
        target = PublicationTarget("github", PR_URL)
        assert publisher.publish(
            PublishRequest(session, target, PublishOptions(min_severity="medium"))
        ).ok
        assert len(client.comments["review"]) == 2 and len(client.comments["issue"]) == 2
        assert publisher.publish(
            PublishRequest(session, target, PublishOptions(min_severity="medium"))
        ).ok
        assert len(client.comments["review"]) == 2 and len(client.comments["issue"]) == 2
        assert publisher.retract(RetractRequest(session, target, UnpublishOptions())).ok
        assert client.comments == {"review": [], "issue": []}
        # A fresh worker starts in the other bundle. Only HTTP is faked; saved
        # configuration resolution, auto selection, projection and rendering run.
        worker = subprocess.run(
            [
                sys.executable,
                "-c",
                _FAKE_HTTP_WORKER,
                "publish",
                str(session),
                json.dumps({"dry_run": True, "min_severity": "medium"}),
                json.dumps([client.metadata, client.files, client.refs, client.comparison]),
            ],
            env={
                **os.environ,
                ENV_VAR: str(resolve_bundle("inspectorx")),
                "GH_TOKEN": "offline-fixture-token",
                "GITHUB_TOKEN": "",
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert worker.returncode == 0, worker.stdout + worker.stderr
        preview = json.loads((session / "threads.json").read_text(encoding="utf-8"))
        assert preview["provider"] == "github"
        assert [c["family"] for c in preview["comments"]] == ["issue", "review", "issue", "review"]
        assert all(
            c["payload"]["commit_id"] == source
            for c in preview["comments"]
            if c["family"] == "review"
        )
    finally:
        set_config_root(None)


_FAKE_HTTP_WORKER = """
import io, json, sys, urllib.parse, urllib.request
metadata, files, refs, comparison = json.loads(sys.argv.pop())
def offline_open(self, request, **kwargs):
    url = urllib.parse.urlsplit(request.full_url)
    assert url.hostname == "api.github.com", "Unexpected destination"
    if url.path == "/user":
        body = {"id": 42}
    elif url.path in refs:
        body = refs[url.path]
    elif url.path.startswith("/repos/contoso/examplerepo/compare/"):
        assert url.path.endswith(comparison["base_commit"]["sha"] + "..." + metadata["head"]["sha"])
        body = comparison
    elif url.path.endswith("/comments"):
        body = []
    elif url.path.endswith("/files"):
        body = files
    elif url.path == "/repos/contoso/examplerepo/pulls/7":
        body = metadata
    else:
        raise AssertionError("Unexpected endpoint")
    response = io.BytesIO(json.dumps(body).encode())
    response.geturl = lambda: request.full_url
    response.headers = {}
    return response
urllib.request.OpenerDirector.open = offline_open
from roundtable.artifact_worker import main
raise SystemExit(main())
"""
