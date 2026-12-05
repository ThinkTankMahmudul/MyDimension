"""OneDrive (Microsoft Graph) for My Universe.

Same shape as the Google Drive side: one connected Microsoft account
= one storage account in the pool. Files live in a ``My Universe``
folder in that account's OneDrive (``Photos`` / ``Videos`` / ``Files``
subfolders); only the Graph item id + metadata are stored here.

Auth is plain OAuth 2.0 over httpx (no SDK): the Azure app needs
delegated ``Files.ReadWrite`` + ``User.Read`` + ``offline_access`` so
a refresh token is issued and the account email can be read from
``/me`` (``Files.ReadWrite`` alone cannot read the profile — the same
trap that broke the first Google connect). The refresh token is
encrypted before storage (same Fernet helper as Drive) and an access
token is minted per call — access tokens are never stored.

Setup needed before OneDrive connect works (one-time, in Azure Portal):
register an app (personal Microsoft accounts allowed), add redirect
URI ``<FRONTEND_ORIGIN>/api/universe/onedrive/callback``, then set
``MS_CLIENT_ID`` / ``MS_CLIENT_SECRET`` in Vercel env vars. Until then
every OneDrive call raises OneDriveNotConfiguredError and the routes
answer with a friendly 503.
"""
from __future__ import annotations

import logging
import urllib.parse

from ..core.config import settings
from .universe import UNIVERSE_ROOT_FOLDER, UNIVERSE_SUBFOLDERS

logger = logging.getLogger("mydimension.onedrive")

MS_AUTH_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
MS_TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
# Files.ReadWrite lets the app read/write only the files it creates
# via its own folder; User.Read is required to read the account email
# from /me; offline_access is what returns a refresh token. The Azure
# app registration must list all three under API permissions.
MS_SCOPES = "Files.ReadWrite User.Read offline_access"


class OneDriveNotConfiguredError(Exception):
    """The Microsoft (Azure) app for OneDrive is not set up yet."""


class OneDriveError(Exception):
    """A OneDrive / Graph call failed (friendly message)."""


def _require_configured() -> None:
    if not settings.onedrive_configured:
        raise OneDriveNotConfiguredError(
            "OneDrive is not set up yet. Ask the owner to add the Microsoft "
            "app (MS_CLIENT_ID / MS_CLIENT_SECRET) in the server settings."
        )


def build_onedrive_auth_url(state: str) -> str:
    """Microsoft consent URL for OneDrive (offline access)."""
    _require_configured()
    params = {
        "client_id": settings.ms_client_id,
        "response_type": "code",
        "redirect_uri": settings.ms_redirect_uri,
        "scope": MS_SCOPES,
        "response_mode": "query",
        "state": state,
    }
    return f"{MS_AUTH_URL}?{urllib.parse.urlencode(params)}"


def exchange_code_for_tokens(code: str) -> dict:
    """Exchange an OAuth code for tokens (must include a refresh token)."""
    import httpx

    _require_configured()
    try:
        resp = httpx.post(MS_TOKEN_URL, data={
            "client_id": settings.ms_client_id,
            "client_secret": settings.ms_client_secret,
            "code": code,
            "redirect_uri": settings.ms_redirect_uri,
            "grant_type": "authorization_code",
        }, timeout=15)
        resp.raise_for_status()
        tokens = resp.json()
    except Exception as exc:
        raise OneDriveError(
            "OneDrive could not be connected. Please try again.") from exc
    if not tokens.get("refresh_token"):
        raise OneDriveError(
            "Microsoft did not return a lasting OneDrive connection. "
            "Please try connecting again.")
    return tokens


def refresh_access_token(refresh_token: str) -> dict:
    """Mint a fresh access token from a refresh token."""
    import httpx

    _require_configured()
    try:
        resp = httpx.post(MS_TOKEN_URL, data={
            "client_id": settings.ms_client_id,
            "client_secret": settings.ms_client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        raise OneDriveError(
            "OneDrive needs reconnecting — its saved connection no longer "
            "works. Please disconnect it and connect it again.") from exc


def _graph(access_token: str, method: str, path: str, **kwargs):
    """One Graph call with the access token; raises OneDriveError."""
    import httpx

    headers = {"Authorization": f"Bearer {access_token}"}
    headers.update(kwargs.pop("headers", {}) or {})
    try:
        resp = httpx.request(method, GRAPH_BASE + path,
                             headers=headers, timeout=30, **kwargs)
        resp.raise_for_status()
        return resp
    except Exception as exc:
        raise OneDriveError("OneDrive could not complete that request.") from exc


def get_account_email(access_token: str) -> str:
    """The Microsoft account's email (for the account label)."""
    data = _graph(access_token, "GET", "/me?$select=mail,userPrincipalName").json()
    email = (data.get("mail") or data.get("userPrincipalName") or "").strip().lower()
    if not email:
        raise OneDriveError("Microsoft did not return an account email.")
    return email


def get_quota(access_token: str) -> tuple[int, int]:
    """(total, used) bytes for this OneDrive account."""
    data = _graph(access_token, "GET", "/me/drive?$select=quota").json()
    quota = data.get("quota") or {}
    return int(quota.get("total") or 0), int(quota.get("used") or 0)


class OneDriveService:
    """Upload/download/delete/quota for one OneDrive account.

    Built from a decrypted refresh token; an access token is minted
    per call, so a revoked token fails fast with a friendly error
    instead of silently serving stale data.
    """

    def __init__(self, refresh_token: str) -> None:
        self._refresh_token = refresh_token

    def _access_token(self) -> str:
        tokens = refresh_access_token(self._refresh_token)
        # A refresh can rotate the refresh token; keep the newest one
        # so the stored token never goes stale.
        if tokens.get("refresh_token"):
            self._refresh_token = tokens["refresh_token"]
        return tokens["access_token"]

    @property
    def current_refresh_token(self) -> str:
        return self._refresh_token

    def quota(self) -> tuple[int, int]:
        return get_quota(self._access_token())

    def upload(self, file_name: str, mime_type: str, data: bytes,
               kind: str) -> str:
        """Upload original bytes; return the Graph item id.

        Simple upload (PUT ...:/content) — 250 MB cap, which is also
        the pool-wide file limit, so this can never be hit by surprise.
        """
        token = self._access_token()
        subfolder = UNIVERSE_SUBFOLDERS.get(kind, "Files")
        path = (f"/me/drive/root:/{UNIVERSE_ROOT_FOLDER}/{subfolder}/"
                f"{urllib.parse.quote(file_name)}:/content")
        resp = _graph(token, "PUT", path, content=data,
                      headers={"Content-Type": mime_type})
        return resp.json()["id"]

    def download(self, item_id: str) -> bytes:
        token = self._access_token()
        resp = _graph(token, "GET", f"/me/drive/items/{item_id}/content")
        return resp.content

    def delete(self, item_id: str) -> None:
        token = self._access_token()
        _graph(token, "DELETE", f"/me/drive/items/{item_id}")


def get_onedrive_service_for_account(refresh_token_enc: str) -> OneDriveService:
    """OneDrive service from a stored (encrypted) refresh token."""
    from .drive_auth import decrypt_refresh_token

    return OneDriveService(decrypt_refresh_token(refresh_token_enc))
