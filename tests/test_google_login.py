"""Tests for Google sign-in with the admin allowlist.

Live finding (2026-12-05): the login page had no Google button and
the backend rejected every Google account except the owner, so the
5 admin emails could not sign in at all — the admin pool was only
reachable from the owner's session. Now: the login page links to
/auth/google/login, the backend allows ADMIN_EMAIL + ADMIN_EMAILS,
and a verified user row is created on first Google sign-in.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api.routes_auth import _ensure_google_user  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.security import SESSION_COOKIE, create_session_token  # noqa: E402
from app.main import app  # noqa: E402
from app.services.auth_service import AuthError, AuthService  # noqa: E402
from app.services.database_manager import db_manager  # noqa: E402
from app.services.universe import pool_id_for_user  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)
ADMIN2 = "fatima.tj2004@gmail.com"


@pytest.fixture(autouse=True)
def _admin_emails_env(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", ADMIN2 + ",other-admin@example.com")


def _service(monkeypatch, claims):
    """AuthService with Google's token verification stubbed out."""
    from google.oauth2 import id_token as google_id_token

    monkeypatch.setattr(google_id_token, "verify_oauth2_token",
                        lambda token, request, audience: claims)
    return AuthService(google_client_id="test-client-id")


def test_owner_google_sign_in_allowed(monkeypatch):
    svc = _service(monkeypatch, {"email": settings.admin_email,
                                 "email_verified": True})
    assert svc.verify_id_token("x")["email"] == settings.admin_email
    assert svc.create_session(settings.admin_email)


def test_admin_allowlist_google_sign_in_allowed(monkeypatch):
    svc = _service(monkeypatch, {"email": ADMIN2, "email_verified": True,
                                 "name": "Fatima"})
    assert svc.verify_id_token("x")["email"] == ADMIN2
    assert svc.create_session(ADMIN2)


def test_non_admin_google_sign_in_rejected(monkeypatch):
    svc = _service(monkeypatch, {"email": "stranger@example.com",
                                 "email_verified": True})
    with pytest.raises(AuthError):
        svc.verify_id_token("x")
    with pytest.raises(AuthError):
        svc.create_session("stranger@example.com")


def test_unverified_google_email_rejected(monkeypatch):
    svc = _service(monkeypatch, {"email": ADMIN2, "email_verified": False})
    with pytest.raises(AuthError):
        svc.verify_id_token("x")


def test_ensure_google_user_creates_verified_row_and_admin_pool():
    db_manager._users.pop(ADMIN2, None)
    user = _ensure_google_user({"email": ADMIN2, "name": "Fatima"})
    assert user["email"] == ADMIN2
    assert user["is_verified"] is True
    # Idempotent: second sign-in reuses the same row.
    again = _ensure_google_user({"email": ADMIN2, "name": "Fatima"})
    assert again["id"] == user["id"]
    # The whole point: this session lands in the shared admin pool.
    assert pool_id_for_user(user) == "admin"
    # And require_user accepts the session (no 401/403).
    resp = client.get("/api/me",
                      cookies={SESSION_COOKIE: create_session_token(ADMIN2)})
    assert resp.status_code == 200
    assert resp.json()["email"] == ADMIN2


def test_google_login_redirects_to_google(monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "test-client-id")
    resp = client.get("/auth/google/login", follow_redirects=False)
    assert resp.status_code in (302, 303, 307)
    location = resp.headers["location"]
    assert "accounts.google.com" in location
    assert "openid" in location
    assert "select_account" in location
