"""Delivery registries and typed publish/report contracts."""

from .anchor import AnchorDecision, normalize_repo_path
from .commenter import Commenter
from .finding import (
    GroundingUnit,
    PublishableFinding,
    compute_stable_hash,
    locations_of,
    watermark_hashed,
    watermark_plain,
)
from .markdown import clean_markdown, neutralize_fences
from .options import PublishOptions, UnpublishOptions
from .projector import (
    Projector,
    get_projector,
    projected_counts,
    register_projector,
)
from .publishable import PublishableResult
from .publisher import (
    PublicationTarget,
    Publisher,
    PublishOutcome,
    PublishRequest,
    RetractRequest,
    get_publisher,
    register_publisher,
)
from .rendering import (
    DefaultCommenter,
    format_executive_summary,
    min_severity_view,
    publication_footer,
    render_comment,
    severity_ordered,
    summary_stable_hash,
    with_publication_footer,
    with_summary_scope,
)
from .report import (
    Report,
    ReportResult,
    get_report,
    register_report,
)
from .session import (
    read_session_trace,
    read_subject,
    recorded_artifacts_root,
    review_complete,
    session_results_from_trace,
)
from .sink import Sink, SinkOutcome, get_sink

__all__ = [
    "AnchorDecision",
    "Commenter",
    "DefaultCommenter",
    "GroundingUnit",
    "Projector",
    "PublicationTarget",
    "PublishOptions",
    "PublishOutcome",
    "PublishRequest",
    "PublishableFinding",
    "PublishableResult",
    "Publisher",
    "Report",
    "ReportResult",
    "RetractRequest",
    "Sink",
    "SinkOutcome",
    "UnpublishOptions",
    "clean_markdown",
    "compute_stable_hash",
    "format_executive_summary",
    "get_projector",
    "get_publisher",
    "get_report",
    "get_sink",
    "locations_of",
    "min_severity_view",
    "neutralize_fences",
    "normalize_repo_path",
    "projected_counts",
    "publication_footer",
    "read_session_trace",
    "read_subject",
    "recorded_artifacts_root",
    "register_projector",
    "register_publisher",
    "register_report",
    "render_comment",
    "review_complete",
    "session_results_from_trace",
    "severity_ordered",
    "summary_stable_hash",
    "watermark_hashed",
    "watermark_plain",
    "with_publication_footer",
    "with_summary_scope",
]
