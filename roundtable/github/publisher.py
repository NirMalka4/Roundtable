"""Canonical Publisher implementation for saved GitHub PR reviews."""

from __future__ import annotations

import json
import sys

from roundtable.decision import EXIT_ABORTED, EXIT_CLEAN, EXIT_ERROR
from roundtable.delivery import (
    PublishOptions,
    PublishOutcome,
    PublishRequest,
    RetractRequest,
    UnpublishOptions,
    get_projector,
    read_subject,
    recorded_artifacts_root,
    review_complete,
    session_results_from_trace,
)
from roundtable.graph import get_configuration

from .client import GitHubClient
from .identity import parse_change_request
from .ownership import saved_pr
from .publication import run_publish, run_unpublish


class GitHubPublisher:
    name = "github"

    def __init__(self, client: GitHubClient | None = None) -> None:
        self.client = client or GitHubClient()

    def publish(self, request: PublishRequest) -> PublishOutcome:
        return self._run(request, retract=False)

    def retract(self, request: RetractRequest) -> PublishOutcome:
        return self._run(request, retract=True)

    def _run(self, request: PublishRequest | RetractRequest, *, retract: bool) -> PublishOutcome:
        operation = "unpublish" if retract else "publish"
        try:
            if request.target is not None and request.target.provider != self.name:
                raise ValueError("GitHub publisher/target provider mismatch")
            session = str(request.session_dir)
            subject, _ = read_subject(session)
            if subject is None:
                raise ValueError("saved PR provenance is missing")
            options = request.options
            if not isinstance(options, UnpublishOptions if retract else PublishOptions):
                raise ValueError("invalid publication options")
            identity = saved_pr(subject, options.pr_override)
            if request.target is not None:
                target = parse_change_request(request.target.locator or "")
                if (
                    target is None
                    or target.repository.locator != identity.repository.locator
                    or target.locator != identity.locator
                ):
                    raise ValueError("GitHub publisher/target PR mismatch")
            configuration = get_configuration()
            result = get_projector(configuration.projector).project(
                session_results_from_trace(session),
                session_dir_path=session,
            )
            if result is None:
                raise ValueError("saved review has no projectable terminal result")
            if retract:
                assert isinstance(options, UnpublishOptions)
                report = run_unpublish(
                    result, subject, options, session_dir=session, client=self.client
                )
            else:
                assert isinstance(options, PublishOptions)
                report = run_publish(
                    result,
                    subject,
                    options,
                    configuration,
                    session_dir=session,
                    client=self.client,
                    artifacts_root=recorded_artifacts_root(session),
                    review_complete=review_complete(session),
                )
        except (ValueError, RuntimeError, OSError) as err:
            print(f"[{operation}] BLOCKED — {err}", file=sys.stderr)
            return PublishOutcome(False, EXIT_ABORTED, str(err))
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        return PublishOutcome(
            report.ok, EXIT_CLEAN if report.ok else EXIT_ERROR, report.partial_error or ""
        )
