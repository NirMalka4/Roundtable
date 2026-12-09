"""SDK pre-tool policy for bounded shell/test waits."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from roundtable.graph import ToolPolicy

from ..result import ExecutionPolicy


def resolve_execution_policy(policy: ToolPolicy | None) -> ExecutionPolicy | None:
    """Resolve graph-owned SDK-native limits into backend telemetry."""
    if policy is None:
        return None
    if not policy.tool_names:
        return None
    shell_name = "bash" if policy.bash is not None else "powershell"
    poll_name = "read_bash" if policy.read_bash is not None else "read_powershell"
    shell = policy.bash or policy.powershell
    poll = policy.read_bash or policy.read_powershell
    return ExecutionPolicy(
        shell_invocation_cap_s=float(shell.invocation_cap_seconds) if shell else None,
        background_poll_cap_s=float(poll.poll_cap_seconds) if poll else None,
        detached_allowed=shell.detached_allowed if shell else None,
        shell_tool=shell_name,
        poll_tool=poll_name,
    )


def _bounded(value: Any, limit: float) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, int(min(value, limit)))


def enforce_tool_deadlines(
    input_data: Mapping[str, Any],
    _context: dict[str, str],
    *,
    policy: ExecutionPolicy,
) -> dict | None:
    """Cap one shell invocation/poll via the SDK's supported pre-tool hook."""
    name = str(input_data.get("toolName") or "").lower()
    args = input_data.get("toolArgs")
    if not isinstance(args, Mapping):
        return None
    modified = dict(args)
    changed = False
    if name == policy.shell_tool:
        if policy.detached_allowed is False and args.get("detach") is True:
            modified["detach"] = False
            changed = True
        if policy.shell_invocation_cap_s is None:
            return {"modifiedArgs": modified} if changed else None
        bounded = _bounded(args.get("initial_wait"), policy.shell_invocation_cap_s)
        if bounded is not None and bounded != args.get("initial_wait"):
            modified["initial_wait"] = bounded
            changed = True
    elif name == policy.poll_tool:
        if policy.background_poll_cap_s is None:
            return None
        bounded = _bounded(args.get("delay"), policy.background_poll_cap_s)
        if bounded is not None and bounded != args.get("delay"):
            modified["delay"] = bounded
            changed = True
    else:
        return None
    return {"modifiedArgs": modified} if changed else None


def tool_deadline_hooks(policy: ExecutionPolicy) -> dict[str, Any]:
    def enforce(input_data: Mapping[str, Any], context: dict[str, str]) -> dict | None:
        return enforce_tool_deadlines(
            input_data,
            context,
            policy=policy,
        )

    return {"on_pre_tool_use": enforce}
