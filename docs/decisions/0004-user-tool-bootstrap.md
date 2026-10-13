# ADR 0004: User-level tool bootstrap

**Status:** Accepted (2026-09-14)

**Amended:** 2026-10-12 — one live Copilot plugin and atomic runtime/plugin
updates.

The default bootstrap installs Roundtable as a user-level `uv` tool. It prefers
the latest release from a configured feed and prepares authentication support
before discovery/download. Without a source, or when feed acquisition fails,
it explains the reason and attempts a non-editable installation from the
current checkout. It does not guess a Git URL or acquire the unrelated public
PyPI package with the same name.

Managed registration is part of the verified feed attempt. Bootstrap registers
one local marketplace, `roundtable-local`, and one live plugin, `roundtable`,
containing the `roundtable-review` and `roundtable-evaluation-pr` skills. A
wheel without that lifecycle is an explicit registration failure even when
both aliases work; bootstrap retains the evidence and attempts checkout
fallback.

It updates the shell path and verifies both `roundtable` and `rt`, so users can
run either command from a new terminal without activating a repository environment.

Contributor setup remains separate:
`python scripts/bootstrap.py --contributor` creates a checkout-local `.venv`
with development, lint, and type-checking extras.

While Azure Artifacts remains the release channel, authentication support
(`pip`, `keyring`, and `artifacts-keyring`) is prepared in an isolated
acquisition environment before the first feed request. `--update-source`
does not require `--ado-updates`; the latter remains compatible syntax.
Only the validated, non-secret source URL is atomically persisted in
Roundtable's cross-platform user `update.yaml`. Source precedence is explicit
CLI, environment, nearest workspace, persisted user setting, then unset; no
feed is built in. Pins, pending operations, and plugin ownership are stored
separately to preserve historical source-settings readers.

**Consequences:** rerunning bootstrap replaces the existing user-level
Roundtable tool with the selected feed release or checkout fallback;
contributor environments remain local and independently managed. Managed
installations check each eligible startup non-interactively, honoring
`ROUNDTABLE_NO_UPDATE_CHECK` and its existing legacy compatibility.
On Windows, Linux, and macOS, the current command runs on the old verified
runtime; replacement waits until the command and launcher exit, and the next
invocation uses the new runtime. Help/version/static/dry-run and updater/probe
invocations are excluded from automatic installation. Successful automatic
updates are silent; a failure is surfaced once until its state changes.

Explicit `update X.Y.Z` pins persist only after verified runtime and plugin
success; `update latest` clears the pin on the same basis. `update list` and
`update --list` show published releases with bounded descriptions from the
packaged root changelog. Installed-note fallback is explicitly partial;
unavailable descriptions are not invented.

The authored plugin tree follows the Agent Plugins 1.0 layout under
`.github/plugin` and `plugins/roundtable`. Packaging copies exactly that static
tree into the wheel. Copilot registers the stable Roundtable-owned marketplace
directory as `source: live`; updates atomically replace that directory and the
uv runtime in one external transaction. No target runtime is invoked to
install, refresh, or remove a skill while the updater owns the installation
lock.

Version 4.9.0 is the managed update and rollback floor. Existing 4.6.x through
4.8.x installations migrate by rerunning checkout bootstrap once. Bootstrap
removes only bounded known legacy names/patterns and destinations recorded in
the later standalone-skill registry; it does not scan for arbitrary
`roundtable-*` directories or guess unrecorded 4.6 custom destinations.

Update and uninstall rollback restore the runtime, aliases, marketplace, and
managed record before reporting failure. Checkout bootstrap is the repair
boundary if rollback itself is incomplete; there is no second maintenance
downloader or compatibility protocol.

Acquisition and replacement failures retain sanitized phase/source/exit or
timeout evidence and rollback results. Native Windows/Linux/macOS CI is
mandatory; platform mocks do not prove lifecycle support. See
[installation](../installation.md).

**Rejected:** a checkout-local `.venv` as the default user installation because
it requires activation in every terminal; a hard-coded private feed because
public clone installation must not require internal credentials; synchronous
in-command replacement because it can race active runtimes and Windows
launchers; a separately authored release catalog because it would drift from
the changelog; copied per-skill installation because it duplicates ownership
and makes runtime replacement re-enter the updater; direct local-plugin
installation because Copilot deprecates it in favor of marketplace
registration; a second maintenance downloader because bootstrap already owns
migration and repair. Feed-first acquisition is safe only with explicit
configuration, authentication before acquisition, and an explained checkout
fallback.
