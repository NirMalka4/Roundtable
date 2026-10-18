# Roundtable

**Build a team of AI agents as a graph, run it reliably, and inspect how they
reached one result.**

Roundtable is a generic engine for multi-agent workflows. You define the agents,
how work moves between them, and what their outputs must satisfy. Roundtable
runs the team, retries rejected output, and saves the execution so you can
understand the final result.

**Buddies** is one application of the engine. It reviews a code change with six
specialists, checks their evidence and suggested fixes, and produces one
reconciled verdict:

![Animated synthetic Buddies report: summary cards sit above the execution graph as six specialist reviewers, deterministic evidence stages, remediation, judging, and the final verdict complete.](docs/assets/demo/roundtable-buddies.gif)

[Explore the full architecture](docs/architecture.md).

What the engine provides:

- **Coordinated work:** agents run in parallel or sequence through explicit
  dependencies.
- **Checked output:** invalid results receive feedback instead of silently
  passing through.
- **Inspectable runs:** an interactive report shows the graph, attempts,
  evidence, and final result.

The broader **InspectorX** code-review team is also included. You can create
other workflows without changing the engine.

## Try Roundtable

### Install

You need Python 3.12+, Git, and the GitHub Copilot CLI installed and signed in.

```text
git clone https://github.com/NirMalka4/Roundtable.git roundtable
cd roundtable
python scripts/bootstrap.py
```

Bootstrap installs from the checkout when no package-index update source is
configured. There is no official release feed.

```text
roundtable --version
roundtable doctor --static
```

If `roundtable` is not found, open a new terminal. `rt` is the shorter alias.
For updates, uninstalling, private feeds, or troubleshooting, see the
[installation guide](docs/installation.md).

### Run without spending model tokens

Run Buddies with deterministic sample responses:

```text
roundtable review . --base-branch HEAD --simulate
```

This exercises the pipeline, not your code's correctness. Sample responses can
fail validation. The command prints a session directory to inspect offline:

```text
roundtable view <session-dir>
roundtable report <session-dir> --no-open
```

Reports and session artifacts can contain repository data, prompts, responses,
and local paths. Inspect and redact them before sharing.

### Review a PR or local branch

Use a full **Azure DevOps or GitHub.com PR URL**. Roundtable detects the provider;
no local checkout is needed.

```text
roundtable review --pr <pr-url>
```

Or review the committed diff of a clean local branch:

```text
roundtable review .
```

Commit staged or unstaged changes and remove or ignore untracked files first.
No push or `origin` remote is required. Reviews run from pinned, isolated
snapshots, not your checkout. Buddies is the default team; add `--config inspectorx`
for the broader team.

For a follow-up, use the saved session from the previous completed review of that
PR:

```text
roundtable review --pr <pr-url> --since-review <saved-session>
```

Without `--since-review`, the review is full. A delta verdict covers only new
changes: it does not approve the whole PR or resolve earlier findings. See
[consecutive reviews](docs/cli-reference.md#consecutive-reviews) for baseline
requirements.

### Publish or retract comments

Reviews do not post comments by default. Add `--publish` to a PR review to post
immediately, or preview and publish its saved result:

```text
roundtable publish <saved-session> --dry-run
roundtable publish <saved-session>
roundtable unpublish <saved-session> --dry-run
roundtable unpublish <saved-session>
```

Inspect the dry-run JSON before posting. Publication refuses stale PR snapshots;
review again if either branch moved. Retraction removes only that saved run's
owned comments and remains available after the PR changes.

PR credentials and comment permissions are separate from Copilot sign-in. See
the [Azure DevOps](docs/azure-devops.md) and [GitHub](docs/github.md) guides for
setup and provider-specific behavior. GitHub Enterprise and publishing local
branch sessions to GitHub PRs are not supported.

## Build another workflow

Roundtable is not limited to code review. A bundle defines the agents, prompts,
dependencies, tools, validation, and output for another workflow:

```text
roundtable run --config <bundle-directory> --input Source=payload.txt --backend copilot --out artifacts
```

Start with the [architecture](docs/architecture.md), [backend
contract](docs/backends.md), and [provider contracts](docs/providers.md).
For bounded revision regions, see [cyclic workflows](docs/cyclic-workflows.md)
and its complete deterministic example.

## Learn more

- [Architecture](docs/architecture.md)
- [Installation and updates](docs/installation.md)
- [Azure DevOps integration](docs/azure-devops.md)
- [GitHub integration](docs/github.md)
- [CLI reference](docs/cli-reference.md)
- [Contributing](CONTRIBUTING.md)
- [Changelog](CHANGELOG.md)
