from __future__ import annotations

import json
from dataclasses import replace

import pytest

from roundtable.delivery import Commenter, DefaultCommenter, summary_stable_hash, watermark_hashed
from roundtable.github import GitHubError
from roundtable.github.ownership import BODY_LIMIT, Ownership
from roundtable.types import ReviewScope

from .conftest import SOURCE, TARGET
from .test_publication import publish, retract


@pytest.fixture
def buddies_plan(plan):
    from roundtable.configs.buddies.plugins.commenter import BuddiesCommenter

    renderer = BuddiesCommenter(
        {
            "claims": [{"disposition": "upheld", "severity": "high"}],
            "verdict": {"intent": "Synthetic intent.", "summary": "Synthetic ruling."},
        },
        contexts={},
    )
    return replace(plan, commenter=renderer)


@pytest.mark.parametrize("scope", ["full", "incremental"])
def test_summary_is_first_collapsed_owned_and_retractable_with_coverage(
    buddies_plan,
    subject,
    configuration,
    client,
    tmp_path,
    scope,
):
    if scope == "incremental":
        subject["reviewScope"] = ReviewScope(
            "incremental",
            "c" * 40,
            "two-dot",
            "c" * 40,
            "d" * 64,
        ).to_dict()
    report = publish(buddies_plan, subject, configuration, client, tmp_path, min_severity="medium")
    assert report.ok
    assert [r.identity for r in report.results] == ["__summary__", "single", "multi", "fallback"]
    first_write = next(c for c in client.calls if c[0] == "POST")
    assert first_write[1] == "/repos/contoso/examplerepo/issues/7/comments"
    body = client.comments["issue"][0]["body"]
    assert first_write[2]["body"] == body
    assert (
        "<details>\n<summary>⛔ REJECT — a claim was upheld and it breaks the release</summary>"
        in body
    )
    assert "<details open" not in body and body.endswith("</details>")
    assert "Synthetic intent." in body and "Synthetic ruling." in body
    label = (
        "Full captured PR snapshot"
        if scope == "full"
        else "Incremental delta only; earlier changes were not re-reviewed"
    )
    assert label in body and SOURCE in body and TARGET in body
    assert tmp_path.name in body
    assert "**3 comments selected**" in body and "posted**" not in body
    owner = Ownership.from_subject(subject, tmp_path.name, 42)
    targets = {"__summary__": summary_stable_hash(owner.run_id, buddies_plan.all_findings)}
    assert owner.match(client.comments["issue"][0], targets) == "__summary__"
    repeated = publish(
        buddies_plan, subject, configuration, client, tmp_path, min_severity="medium"
    )
    assert all(r.status == "skipped" for r in repeated.results)
    assert [r.comment_id for r in repeated.results] == [r.comment_id for r in report.results]
    removed = retract(buddies_plan, subject, client, tmp_path)
    assert removed.ok and {r.comment_id for r in removed.results} == {
        r.comment_id for r in report.results
    }
    assert client.comments == {"review": [], "issue": []}


def test_dry_run_orders_summary_before_all_finding_payloads(
    buddies_plan,
    subject,
    configuration,
    client,
    tmp_path,
):
    report = publish(buddies_plan, subject, configuration, client, tmp_path, dry_run=True)
    preview = json.loads((tmp_path / "threads.json").read_text(encoding="utf-8"))
    assert report.ok
    assert [c["identity"] for c in preview["comments"]] == [
        "__summary__",
        "single",
        "multi",
        "fallback",
        "low",
    ]
    assert (
        "<details>\n<summary>⛔ REJECT — a claim was upheld and it breaks the release</summary>"
        in preview["comments"][0]["payload"]["body"]
    )
    assert client.comments == {"review": [], "issue": []}


@pytest.mark.parametrize("failure", ["failed", "ambiguous"])
def test_summary_describes_selections_not_delivery_after_later_write_failure(
    buddies_plan,
    subject,
    configuration,
    client,
    tmp_path,
    failure,
):
    def fail_after_summary(fake):
        fake.after_post = None
        fake.post_error = GitHubError(
            "synthetic failure", status=403, ambiguous=failure == "ambiguous"
        )

    client.after_post = fail_after_summary
    report = publish(buddies_plan, subject, configuration, client, tmp_path, min_severity="medium")
    assert not report.ok
    assert [r.status for r in report.results] == [
        "posted",
        failure,
        "not-attempted",
        "not-attempted",
    ]
    assert report.results[0].identity == "__summary__"
    assert len(client.comments["issue"]) == 1 and client.comments["review"] == []
    body = client.comments["issue"][0]["body"]
    assert "**3 comments selected**" in body and "posted**" not in body
    assert "not confirmed delivered" in body and "Partial delivery is possible" in body
    client.post_error = None
    resumed = publish(buddies_plan, subject, configuration, client, tmp_path, min_severity="medium")
    assert resumed.ok and resumed.results[0].status == "skipped"
    assert len(client.comments["issue"]) == 2 and len(client.comments["review"]) == 2


def test_existing_buddies_summary_contract_keeps_its_posted_wording_and_no_container(buddies_plan):
    body = buddies_plan.commenter.render_summary(
        "saved-run",
        "REJECT",
        buddies_plan.all_findings,
        published=buddies_plan.all_findings[:2],
    )
    assert "### ⛔ REJECT — a claim was upheld and it breaks the release" in body
    assert "**2 comments posted**" in body and "2 held back by the severity floor" in body
    assert "selected**" not in body and "<details>" not in body


def test_existing_custom_buddies_summary_override_is_not_bypassed(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
):
    from roundtable.configs.buddies.plugins.commenter import BuddiesCommenter

    class Custom(BuddiesCommenter):
        def render_summary(self, session_id, verdict, findings, *, published=()):
            return "### Custom ruling — REJECT\n\nCustom narrative retained."

    result = replace(plan, commenter=Custom({}, contexts={}))
    assert publish(result, subject, configuration, client, tmp_path).ok
    body = client.comments["issue"][0]["body"]
    assert "<summary>Custom ruling — REJECT</summary>" in body
    assert "Custom narrative retained." in body


def test_invalid_planned_summary_return_is_refused_before_any_post(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
):
    class Invalid(DefaultCommenter):
        def render_planned_summary(self, *args, **kwargs):
            return {}

    result = replace(plan, commenter=Invalid(configuration))
    with pytest.raises(ValueError, match="summary renderer must return Markdown text"):
        publish(result, subject, configuration, client, tmp_path)
    assert client.comments == {"review": [], "issue": []}


@pytest.mark.parametrize("heading", ["### Custom <verdict> & title", ""])
@pytest.mark.parametrize("long", [False, True])
def test_custom_renderer_payload_title_and_bound_survive_collapsing(
    plan,
    subject,
    configuration,
    client,
    tmp_path,
    heading,
    long,
):
    calls = []

    class Custom(DefaultCommenter):
        def render_summary(self, session_id, verdict, findings, *, published=()):
            calls.append([f.id for f in published])
            return (
                watermark_hashed("__summary__", summary_stable_hash(session_id, findings))
                + "\n\n"
                + heading
                + "\n\nCustom narrative.\n\n```python\ncustom()\n```\n\n"
                + ("🧪" * 100000 if long else "Custom ending.")
            )

    renderer = Custom(configuration)
    assert isinstance(renderer, Commenter)
    result = replace(plan, commenter=renderer)
    report = publish(result, subject, configuration, client, tmp_path, min_severity="medium")
    assert report.ok and calls == [["single", "multi", "fallback"]]
    comment = client.comments["issue"][0]
    body = comment["body"]
    title = "Custom &lt;verdict&gt; &amp; title" if heading else "Review — REJECT"
    assert f"<summary>{title}</summary>" in body and body.endswith("</details>")
    assert "<details open" not in body
    assert "Custom narrative.\n\n```python\ncustom()\n```" in body
    assert "Full captured PR snapshot" in body and "not confirmed delivered" in body
    assert len(body.encode("utf-8")) <= BODY_LIMIT
    assert ("comment truncated" in body) == long
    if not long:
        assert "Custom ending." in body
    owner = Ownership.from_subject(subject, tmp_path.name, 42)
    assert (
        owner.match(comment, {"__summary__": summary_stable_hash(owner.run_id, plan.all_findings)})
        == "__summary__"
    )
