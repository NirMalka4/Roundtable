"""Check Roundtable's verified Copilot pair without authenticating or running a turn."""

from __future__ import annotations

import argparse
import asyncio
import os
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from roundtable.backend.sdk.compat import (
    VERIFIED_CLI_VERSION,
    VERIFIED_SDK_PROTOCOL,
    require_sdk,
    resolve_copilot_runtime,
)


async def check(executable: Path) -> str:
    with TemporaryDirectory(prefix="roundtable-handshake-") as home:
        env = {
            key: os.environ[key]
            for key in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC")
            if key in os.environ
        }
        # Offline startup requires a provider and model, but the handshake never calls them.
        env.update(
            HOME=home,
            USERPROFILE=home,
            APPDATA=home,
            LOCALAPPDATA=home,
            XDG_CONFIG_HOME=home,
            TMPDIR=home,
            TEMP=home,
            TMP=home,
            COPILOT_CLI_PATH=str(executable.resolve()),
            COPILOT_OFFLINE="true",
            COPILOT_PROVIDER_BASE_URL="http://127.0.0.1:1",
            COPILOT_MODEL="roundtable-handshake-only",
        )
        runtime = resolve_copilot_runtime(env)
        if runtime.version != VERIFIED_CLI_VERSION:
            raise RuntimeError(
                f"Expected Copilot CLI {VERIFIED_CLI_VERSION}, found {runtime.version}"
            )
        sdk = require_sdk()
        client = sdk.CopilotClient(
            mode="coding-agent",
            runtime=runtime.connection(sdk, base_directory=home, working_directory=home, env=env),
            github={"use_logged_in_user": False},
        )
        try:
            await asyncio.wait_for(client.start(), timeout=30)
            protocol = str((await asyncio.wait_for(client.ping(), timeout=10)).protocol_version)
            if protocol != VERIFIED_SDK_PROTOCOL:
                raise RuntimeError(f"Expected protocol {VERIFIED_SDK_PROTOCOL}, found {protocol}")
        except BaseException:
            with suppress(Exception):
                await asyncio.wait_for(client.stop(), timeout=10)
            raise
        await asyncio.wait_for(client.stop(), timeout=10)
        return f"Copilot CLI {runtime.version}, SDK {runtime.sdk.package}, protocol {protocol}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable", type=Path, help="Path to the pinned native Copilot binary")
    args = parser.parse_args()
    print(f"Offline handshake passed: {asyncio.run(check(args.executable))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
