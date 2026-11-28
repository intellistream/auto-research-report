"""GitHub admission and revocable sessions for the private workbench."""

from .github import GitHubClient, GitHubUnavailable
from .models import AuthConfig, AuthError, CurrentMember, GitHubIdentity
from .security import AuthSecurityMiddleware
from .service import AuthService, require_admin, require_member
from .store import AuthStore

__all__ = [
    "AuthConfig",
    "AuthError",
    "AuthSecurityMiddleware",
    "AuthService",
    "AuthStore",
    "CurrentMember",
    "GitHubClient",
    "GitHubIdentity",
    "GitHubUnavailable",
    "require_admin",
    "require_member",
]
