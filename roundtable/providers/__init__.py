"""Repository and change-request provider contracts."""

from .model import (
    ChangeRequestIdentity,
    ChangeRequestMetadata,
    ChangeRequestMetadataProvider,
    ProviderId,
    RemoteGitAuthorization,
    RemoteGitAuthorizationResolver,
    RepositoryIdentity,
    RevisionProvenance,
)
from .registry import (
    RepositoryProvider,
    canonicalize_remote,
    get_git_authorization_resolver,
    get_provider,
    identify_change_request,
    identify_repository,
    register_git_authorization_resolver,
    register_provider,
)

__all__ = [
    "ChangeRequestIdentity",
    "ChangeRequestMetadata",
    "ChangeRequestMetadataProvider",
    "ProviderId",
    "RemoteGitAuthorization",
    "RemoteGitAuthorizationResolver",
    "RepositoryIdentity",
    "RepositoryProvider",
    "RevisionProvenance",
    "canonicalize_remote",
    "get_git_authorization_resolver",
    "get_provider",
    "identify_change_request",
    "identify_repository",
    "register_git_authorization_resolver",
    "register_provider",
]
