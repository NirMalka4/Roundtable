"""Provider-independent renderer anchor values."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AnchorDecision:
    kind: str
    file_path: str | None
    start_line: int | None
    end_line: int | None
    downgrade_reason: str | None = None


def normalize_repo_path(path: str | None) -> str | None:
    if not path:
        return None
    cleaned = path.strip()
    if cleaned[:2] in ("a/", "b/"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/") or None
