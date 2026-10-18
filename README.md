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
configured. Roundtable does not currently promise installation from public
PyPI.

```text
roundtable --version
roundtable doctor --static
```

If `roundtable` is not found, open a new terminal. `rt` is the shorter alias.
For private feeds or troubleshooting, see the
[installation guide](docs/installation.md).

### Updates

When bootstrap is given a package-index update source, the resulting managed
installation checks it after other Roundtable commands finish. Use these
commands to inspect or select a release:

```text
roundtable update list
roundtable update X.Y.Z --yes
roundtable update latest --yes
```

Selecting `X.Y.Z` pins that version. `latest` returns to automatic updates.
Without a configured update source, the checkout remains the installation
source and automatic updates stay disabled. For configuration and failures, see
[update controls and recovery](docs/installation.md#automatic-updates-run-after-your-command).

This repository does not currently operate an official release feed. Enabling
one later requires an available distribution name, a publish workflow, and a
PyPI-compatible simple index; the update, rollback, and version-selection
foundations are already implemented.

### Uninstall

```text
roundtable uninstall --dry-run
roundtable uninstall --yes
```

Wait for the printed status to report `uninstalled`. The command removes the
managed tool, plugin, and known legacy skill/runtime leftovers while preserving
the saved update source and review artifacts. For older releases or failures, see
[safe uninstall and reinstall](docs/installation.md#uninstall-and-reinstall).

### Run without spending model tokens

Run the complete Buddies graph with deterministic sample responses:

```text
roundtable review . --base-branch HEAD --simulate
```

This is a pipeline check, not a real assessment of your code. It prints a
session directory that you can inspect offline:

```text
roundtable view <session-dir>
roundtable report <session-dir> --no-open
```

Generated reports and session artifacts can include local paths, repository or
pull-request URLs, branches, commit identifiers, prompts, and full agent
responses. Inspect and redact them before sharing.

### Review real code

Live execution requires the GitHub Copilot CLI to be installed and signed in.

```text
# Review the current branch
roundtable review .

# Use the broader InspectorX team
roundtable review . --config inspectorx

# Review an Azure DevOps pull request
roundtable review --pr <azure-devops-pr-url>

# Review a GitHub.com pull request (same-repository or fork)
roundtable review --pr https://github.com/contoso/ExampleRepo/pull/42
```

Local reviews use the committed branch diff. Commit staged or unstaged changes,
and remove or ignore untracked files, before starting. Commits do not need to be
pushed, and the repository does not need an `origin` remote.

Every review runs from a detached snapshot managed by Roundtable, not from your
checkout. Saved local sessions include the Git objects needed to replay that
snapshot without the original repository.

To review only new
changes, use the session path printed by the previous completed review:

```text
roundtable review --pr <azure-devops-pr-url> --since-review <saved-session>
```

Omit `--since-review` for a full review. A delta verdict does not approve the whole
PR or resolve earlier findings. Completed reviews print the copy-ready next command.
See [consecutive reviews](docs/cli-reference.md#consecutive-reviews) for supported
modes and baseline requirements.

Publication is explicit. Both shipped teams select the publisher from the saved
PR identity:

```text
roundtable publish <saved-session> --dry-run
roundtable publish <saved-session>
roundtable unpublish <saved-session> --dry-run
roundtable unpublish <saved-session>
```

Inspect the dry-run JSON before posting. GitHub uses `GH_TOKEN`, `GITHUB_TOKEN`,
or an existing `gh` sign-in; Copilot authentication is separate. See the
[GitHub guide](docs/github.md) for permissions, anchoring, ownership, and partial
failure recovery. Local branch sessions cannot be published to GitHub PRs.

For a postmortem, `eval-pr` reviews a historical change as it existed before
deployment, then publishes the saved result through an evaluation-only ADO
draft:

```text
roundtable eval-pr --from-merge-commit <sha> --repo <path-or-ado-url> --name <evaluation-name>
```

## Build another workflow

Roundtable is not limited to code review. A bundle defines the agents, prompts,
dependencies, tools, validation, and output for another workflow:

```text
roundtable run --config <bundle-directory> --input Source=payload.txt --backend copilot --out artifacts
```

Start with the [architecture](docs/architecture.md), [backend
contract](docs/backends.md), and [provider contracts](docs/providers.md).

## Learn more

- [Architecture](docs/architecture.md)
- [Installation and updates](docs/installation.md)
- [Azure DevOps integration](docs/azure-devops.md)
- [GitHub integration](docs/github.md)
- [CLI reference](docs/cli-reference.md)
- [Contributing](CONTRIBUTING.md)
- [Changelog](CHANGELOG.md)
