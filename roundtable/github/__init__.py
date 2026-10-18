"""GitHub.com review and publication adapter."""

from .auth import resolve_git_authorization, resolve_token
from .client import GitHubClient, GitHubError
from .identity import parse_change_request, parse_repository
from .provider import GitHubProvider
from .publisher import GitHubPublisher

__all__ = [
    "GitHubClient",
    "GitHubError",
    "GitHubProvider",
    "GitHubPublisher",
    "parse_change_request",
    "parse_repository",
    "resolve_git_authorization",
    "resolve_token",
]
