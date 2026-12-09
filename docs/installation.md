# Installation

Roundtable requires Python 3.12+, Git, and the GitHub Copilot CLI installed and
signed in. It installs as a user-level tool on Windows, Linux, and macOS.

The verified Copilot pairing is CLI `1.0.123` with `microsoft-copilot-sdk`
`2.0.10` (wire protocol 4). Roundtable uses the `copilot` executable on `PATH` unless
`COPILOT_CLI_PATH` points to a specific executable. Other CLI versions must pass
the SDK handshake and tool checks; older protocol-3 CLIs do not work with this
SDK. You can keep a different interactive CLI and point
`COPILOT_CLI_PATH` at a separate compatible executable for Roundtable.
When upgrading from the old `github-copilot-sdk`, use bootstrap for the
managed install or a fresh virtual environment for development. Do not
install both SDK distributions in one environment: both import as `copilot`.

## From a clone

Clone the repository, then run:

```text
python scripts/bootstrap.py
```

Bootstrap installs this checkout by default. If an operator explicitly
configures a compatible release source, bootstrap can install its latest
release instead. It also registers the `roundtable` Copilot plugin with these
skills:

- `roundtable-review`
- `roundtable-evaluation-pr`

Verify the result:

```text
roundtable --version
rt --version
roundtable doctor --static
```

Both aliases should report the same version, and doctor should succeed. Open a
new terminal if the commands are not found.

Use `python scripts/bootstrap.py --dry-run` to inspect the plan without changing
the machine.

## Optional: configure a release source

This repository does not currently operate an official release feed. The
updater consumes a PyPI-compatible simple index; arbitrary release assets are
not sufficient.

If your operator provides a compatible index, supply it during installation:

```text
python scripts/bootstrap.py --update-source https://pkgs.dev.azure.com/contoso/ExampleProject/_packaging/ExampleFeed/pypi/simple/
```

The release source is saved for future installs and updates. Credentials are not
stored in Roundtable settings.

If Python dependencies also require an approved index, set `PIP_INDEX_URL` in
the same shell:

```powershell
$env:PIP_INDEX_URL = "https://python-index.example.com/pypi/simple/"
python scripts/bootstrap.py --update-source https://pkgs.dev.azure.com/contoso/ExampleProject/_packaging/ExampleFeed/pypi/simple/
```

If Azure Artifacts requires sign-in, open the feed, select **Connect to feed**,
follow its current **pip** instructions, and rerun bootstrap.

Confirm feed access:

```text
roundtable update list
```

To provide repository-managed releases in the future, maintainers must choose
an available distribution name, publish built packages to a compatible simple
index, add a release workflow, and document its authentication requirements.
No updater implementation change is required for that index contract.

## Automatic updates run after your command

Installations with a configured release source check it during normal commands.
When a new release is available, Roundtable prepares it silently, waits for
other Roundtable commands to finish, then replaces the runtime and live plugin
together. The next command uses the verified update.

Use these commands to inspect or select a release:

```text
roundtable update list
roundtable update X.Y.Z --yes
roundtable update latest --yes
```

- `X.Y.Z` installs and pins that version.
- `latest` returns to automatic updates.

Managed updates require Roundtable 4.9.0 or newer. To migrate from 4.6.x-4.8.x,
run bootstrap once from the latest repository checkout:

```text
python scripts/bootstrap.py
```

Bootstrap registers the plugin and removes known legacy Roundtable and
InspectorX skills plus strictly named failed updater runtime directories. It
does not scan or delete arbitrary user content.

### Recover from a failed update

Follow the error message and inspect the printed status and log paths.

- `rolled-back`: the previous version was restored. Fix the reported cause and
  retry.
- `damaged`: rollback was incomplete. Preserve the diagnostics and rerun the
  current checkout bootstrap with your release source.

Do not repair the managed environment with `pip`.

## Uninstall and reinstall

Close active Roundtable commands, then run:

```text
roundtable uninstall --dry-run
roundtable uninstall --yes
```

The first command shows what will be removed. The second schedules removal
after active processes exit. Wait for the printed status file to contain:

```json
{
  "state": "uninstalled",
  "returncode": 0
}
```

Uninstall removes the managed runtime, aliases, plugin, marketplace, version
pin, and known legacy Roundtable/InspectorX leftovers. It preserves the saved
update source, credentials, review artifacts, unrelated plugins, and unrelated
tools.

If uninstall reports `failed`, `rolled-back`, `damaged`, or
`uninstalled-with-leftovers`, inspect the printed error and log before retrying.

### Older releases without an uninstall command

Use a current checkout:

```text
python scripts/bootstrap.py --uninstall --dry-run
python scripts/bootstrap.py --uninstall --yes
```

### Install latest again

Set `PIP_INDEX_URL` again if your environment requires it, then run:

```text
python scripts/bootstrap.py
roundtable --version
rt --version
roundtable doctor --static
roundtable update list
```

Both aliases should match, doctor should succeed, and `update list` should show
the expected release as installed and latest.

## Troubleshooting

- **Command not found:** open a new terminal if you already ran bootstrap.
  If the command is still missing, run bootstrap from the current checkout.
- **Review skill asks for a numeric PR ID plus a checkout:** that is an obsolete
  standalone skill. Rerun bootstrap from the current checkout to migrate to the
  managed plugin, then restart Copilot. The current skill takes a full PR URL.
- **SDK protocol mismatch:** check the detected CLI executable and versions in
  the error. Use the verified pairing above rather than changing the SDK inside
  the managed installation. `roundtable doctor --static` does not check the
  handshake or live tools.
- **Dependency download failed:** set your approved `PIP_INDEX_URL` and retry.
- **Feed authentication failed:** follow the feed's **Connect to feed** pip
  instructions, then retry.
- **Update or uninstall is waiting:** close other Roundtable commands and read
  the printed status file.
- **Need more evidence:** preserve the printed status and log files, but never
  share tokens, credential-bearing URLs, or environment dumps.
