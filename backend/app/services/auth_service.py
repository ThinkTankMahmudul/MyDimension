"""AuthService: verify Google sign-in and create admin sessions.

Flow: Google OAuth returns an ID token -> verify it with ``google-auth``
(signature, audience, expiry) -> require ``email_verified`` -> allow
only the admin allowlist (``ADMIN_EMAIL`` plus every email in the
``ADMIN_EMAILS`` env var, the same list that shares the My Universe
admin pool). Any other account is rejected here, on the backend, even
if the frontend is modified. Regular users sign up with email +
password instead; admin emails never need a separate sign-up.
"""
from __future__ import annotations

import logging

from ..core.config import settings
from ..core.security import create_session_token
from .universe import is_admin_email

logger = logging.getLogger("mydimension.auth")


class AuthError(Exception):
    """Friendly authentication failure (shown to the user, no internals)."""


class AuthService:
    """Google ID-token verification + session creation."""

    def __init__(self, admin_email: str | None = None,
                 google_client_id: str | None = None) -> None:
        self.admin_email = admin_email or settings.admin_email
        self.google_client_id = google_client_id or settings.google_client_id

    def _is_allowed(self, email: str | None) -> bool:
        """Owner or any ADMIN_EMAILS allowlist email may sign in."""
        if not email:
            return False
        return email == self.admin_email or is_admin_email(email)

    def verify_id_token(self, id_token: str) -> dict:
        """Verify a Google ID token and return its claims (email, name...)."""
        if not self.google_client_id:
            raise AuthError("Google sign-in is not configured yet.")
        try:
            from google.auth.transport import requests as google_requests
            from google.oauth2 import id_token as google_id_token

            claims = google_id_token.verify_oauth2_token(
                id_token, google_requests.Request(), self.google_client_id)
        except Exception as exc:  # invalid signature / expired / wrong audience
            logger.warning("Google ID token verification failed.")
            raise AuthError("Google sign-in could not be verified. Please try again.") from exc
        if not claims.get("email_verified"):
            raise AuthError("Your Google email is not verified.")
        if not self._is_allowed(claims.get("email")):
            raise AuthError("This Google account is not allowed to sign in to MyDimension.")
        return claims

    def create_session(self, email: str) -> str:
        """Create a signed session token for a verified admin email."""
        if not self._is_allowed(email):
            raise AuthError("This Google account is not allowed to sign in to MyDimension.")
        return create_session_token(email)


auth_service = AuthService()
