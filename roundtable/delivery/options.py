"""Options shared by saved-session publication adapters."""

from dataclasses import dataclass


@dataclass(frozen=True)
class PublishOptions:
    min_severity: str | None = None
    dry_run: bool = False
    out_path: str | None = None
    pr_override: str | None = None
    allow_config_drift: bool = False


@dataclass(frozen=True)
class UnpublishOptions:
    dry_run: bool = False
    pr_override: str | None = None
    out_path: str | None = None
