"""Tests for My Universe — the storage pool.

Rules under test (see services/universe.py):
- Admin emails share ONE pool ("admin"); a regular user only ever
  sees their own pool (pool_id = their user id).
- One file, one account: uploads go to the connected account with
  the most free space the file fits in; a file is never split.
- Disconnect hides files (never deletes); reconnect restores them.
- Kinds: image -> photo, video -> video, everything else (incl. mp3)
  -> file. Original bytes are never re-encoded (upload stores the
  exact bytes; download returns them).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api import routes_universe  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.security import SESSION_COOKIE, create_session_token  # noqa: E402
from app.main import app  # noqa: E402
from app.services.database_manager import db_manager  # noqa: E402
from app.services.password_auth import hash_password  # noqa: E402
from app.services.universe import (  # noqa: E402
    ADMIN_POOL_ID,
    choose_account,
    classify_kind,
    is_admin_email,
    make_pool_state,
    pool_id_for_user,
    pool_totals,
    verify_pool_state,
)

client = TestClient(app, raise_server_exceptions=False)
ADMIN_COOKIES = {SESSION_COOKIE: create_session_token(settings.admin_email)}
GB = 1024 ** 3


@pytest.fixture(autouse=True)
def _clean_universe_state():
    """Each test starts with an empty pool: the dev-fallback store is
    shared across the whole pytest session, so accounts/files from an
    earlier test would otherwise change routing decisions here."""
    db_manager._storage_accounts.clear()
    db_manager._universe_files.clear()
    yield
    db_manager._storage_accounts.clear()
    db_manager._universe_files.clear()


def _regular_cookies(email: str = "regular-universe@example.com"):
    """A verified non-admin user + session cookies for them."""
    user = db_manager.get_user_by_email(email)
    if user is None:
        user = db_manager.create_user("Regular User", email,
                                      hash_password("test-password-123"))
        db_manager.set_user_verified(email)
    return {SESSION_COOKIE: create_session_token(email)}, str(user["id"])


def _admin_account(email: str, total: int = 15 * GB, used: int = 0):
    return db_manager.upsert_storage_account(
        ADMIN_POOL_ID, "google_drive", email, "enc-token",
        quota_total=total, quota_used=used)


def _fake_drive(monkeypatch, download_bytes: bytes = b"original-bytes"):
    """Fake Google Drive service: upload returns a fixed remote id and
    records the exact bytes it received (original-quality check)."""

    class FakeDrive:
        def __init__(self):
            self.uploaded: list[bytes] = []

        def upload(self, file_name, mime_type, data, kind, subfolder=None):
            self.uploaded.append(bytes(data))
            return "remote-123"

        def download(self, remote_id):
            assert remote_id == "remote-123"
            return download_bytes

        def delete(self, remote_id):
            return None

        def quota(self):
            return (15 * GB, 0)

    fake = FakeDrive()
    monkeypatch.setattr(routes_universe, "get_drive_service_for_account",
                        lambda token: fake)
    return fake


# -- pure pool logic ------------------------------------------------------

def test_classify_kind():
    assert classify_kind("image/jpeg") == "photo"
    assert classify_kind("image/png") == "photo"
    assert classify_kind("video/mp4") == "video"
    assert classify_kind("video/webm") == "video"
    assert classify_kind("audio/mpeg") == "file"  # mp3 lives in Files
    assert classify_kind("text/plain") == "file"
    assert classify_kind("application/zip") == "file"
    assert classify_kind("application/pdf") == "file"
    assert classify_kind("") == "file"


def test_choose_account_picks_most_free_space_that_fits():
    accounts = [
        {"id": "a", "status": "connected", "quota_total": 15 * GB, "quota_used": 14 * GB},
        {"id": "b", "status": "connected", "quota_total": 15 * GB, "quota_used": 1 * GB},
        {"id": "c", "status": "disconnected", "quota_total": 15 * GB, "quota_used": 0},
    ]
    assert choose_account(accounts, 100)["id"] == "b"
    # 2 GB fits only in b (a has 1 GB free, c is disconnected).
    assert choose_account(accounts, 2 * GB)["id"] == "b"
    # Nothing fits anywhere: refuse instead of splitting the file.
    assert choose_account(accounts, 20 * GB) is None
    assert choose_account([], 100) is None


def test_choose_account_unknown_quota_falls_back_to_first_connected():
    accounts = [{"id": "a", "status": "connected", "quota_total": 0, "quota_used": 0}]
    assert choose_account(accounts, 100)["id"] == "a"


def test_pool_totals_count_connected_only():
    accounts = [
        {"status": "connected", "quota_total": 15 * GB, "quota_used": 5 * GB},
        {"status": "connected", "quota_total": 5 * GB, "quota_used": 1 * GB},
        {"status": "disconnected", "quota_total": 15 * GB, "quota_used": 15 * GB},
    ]
    totals = pool_totals(accounts)
    assert totals["quota_total"] == 20 * GB
    assert totals["quota_used"] == 6 * GB
    assert totals["quota_free"] == 14 * GB
    assert totals["connected_accounts"] == 2
    assert totals["total_accounts"] == 3


def test_admin_allowlist_from_env(monkeypatch):
    assert is_admin_email(settings.admin_email)
    assert is_admin_email(settings.admin_email.upper())
    assert not is_admin_email("someone-else@example.com")
    monkeypatch.setenv("ADMIN_EMAILS",
                       "fatima.tj2004@gmail.com, marshihamehrin@gmail.com")
    assert is_admin_email("fatima.tj2004@gmail.com")
    assert is_admin_email("marshihamehrin@gmail.com")
    assert not is_admin_email("ahmedabdullahcse@gmail.com")
    assert pool_id_for_user({"email": "fatima.tj2004@gmail.com", "id": "x"}) == ADMIN_POOL_ID
    assert pool_id_for_user({"email": "plain@example.com", "id": "user-9"}) == "user-9"


def test_pool_state_sign_and_verify():
    state = make_pool_state("admin", "google_drive")
    assert verify_pool_state(state) == ("admin", "google_drive")
    assert verify_pool_state(state.replace("google_drive", "onedrive")) is None
    assert verify_pool_state("user-1.nosig") is None
    assert verify_pool_state("") is None


# -- API: pool identity + isolation ---------------------------------------

def test_pool_endpoint_admin_sees_admin_pool():
    resp = client.get("/api/universe/pool", cookies=ADMIN_COOKIES)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pool_id"] == "admin"
    assert body["is_admin_pool"] is True
    assert body["is_admin"] is True
    assert "accounts" in body


def test_pool_endpoint_regular_user_sees_only_own_pool():
    cookies, user_id = _regular_cookies()
    resp = client.get("/api/universe/pool", cookies=cookies)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pool_id"] == user_id
    assert body["is_admin_pool"] is False
    assert body["accounts"] == []


def test_regular_user_cannot_see_admin_files():
    _admin_account("isolation-admin@example.com")
    db_manager.create_universe_file(
        ADMIN_POOL_ID, "google_drive", "remote-admin-1",
        "admin-secret-photo.jpg", "image/jpeg", "photo", 1234,
        storage_account_id=None)
    cookies, _user_id = _regular_cookies()
    resp = client.get("/api/universe/files", cookies=cookies)
    assert resp.status_code == 200, resp.text
    names = [f["file_name"] for f in resp.json()]
    assert "admin-secret-photo.jpg" not in names
    resp = client.get("/api/universe/files", cookies=ADMIN_COOKIES)
    assert resp.status_code == 200, resp.text
    assert "admin-secret-photo.jpg" in [f["file_name"] for f in resp.json()]


def test_pool_requires_login():
    assert client.get("/api/universe/pool").status_code == 401


def test_list_files_rejects_bad_kind():
    resp = client.get("/api/universe/files?kind=bogus", cookies=ADMIN_COOKIES)
    assert resp.status_code == 400


# -- API: upload routing + original bytes ---------------------------------

def test_upload_without_connected_storage_is_503():
    cookies, _user_id = _regular_cookies("no-storage-user@example.com")
    resp = client.post("/api/universe/upload", cookies=cookies,
                       files={"file": ("pic.jpg", b"data", "image/jpeg")})
    assert resp.status_code == 503


def test_upload_goes_to_account_with_most_free_space(monkeypatch):
    _admin_account("upload-a@example.com", total=15 * GB, used=14 * GB)
    target = _admin_account("upload-b@example.com", total=15 * GB, used=1 * GB)
    fake = _fake_drive(monkeypatch)
    resp = client.post("/api/universe/upload", cookies=ADMIN_COOKIES,
                       files={"file": ("pic.jpg", b"bytes-bytes", "image/jpeg")})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "photo"
    assert body["file_name"] == "pic.jpg"
    assert body["storage_account_id"] == target["id"]
    # The provider received the exact bytes — no re-encoding.
    assert fake.uploaded == [b"bytes-bytes"]


def test_upload_refused_when_no_account_fits(monkeypatch):
    _admin_account("small-quota@example.com", total=100, used=0)
    _fake_drive(monkeypatch)
    resp = client.post("/api/universe/upload", cookies=ADMIN_COOKIES,
                       files={"file": ("big.bin", b"x" * 1000,
                                       "application/octet-stream")})
    assert resp.status_code == 507, resp.text


def test_download_returns_original_bytes(monkeypatch):
    account = _admin_account("download-a@example.com")
    fake = _fake_drive(monkeypatch, download_bytes=b"original-bytes")
    record = db_manager.create_universe_file(
        ADMIN_POOL_ID, "google_drive", "remote-123",
        "pic.jpg", "image/jpeg", "photo", 14,
        storage_account_id=account["id"])
    resp = client.get(f"/api/universe/files/{record['id']}/download",
                      cookies=ADMIN_COOKIES)
    assert resp.status_code == 200, resp.text
    assert resp.content == b"original-bytes"
    assert "pic.jpg" in resp.headers["content-disposition"]


def test_disconnect_hides_files_until_reconnect():
    account = _admin_account("disconnect-a@example.com")
    db_manager.create_universe_file(
        ADMIN_POOL_ID, "google_drive", "remote-disc-1",
        "hidden-photo.jpg", "image/jpeg", "photo", 100,
        storage_account_id=account["id"])
    resp = client.get("/api/universe/files", cookies=ADMIN_COOKIES)
    assert "hidden-photo.jpg" in [f["file_name"] for f in resp.json()]
    resp = client.post(
        f"/api/universe/accounts/{account['id']}/disconnect",
        cookies=ADMIN_COOKIES)
    assert resp.status_code == 200, resp.text
    resp = client.get("/api/universe/files", cookies=ADMIN_COOKIES)
    assert "hidden-photo.jpg" not in [f["file_name"] for f in resp.json()]
    # Reconnecting the same account restores the same files.
    db_manager.upsert_storage_account(
        ADMIN_POOL_ID, "google_drive", "disconnect-a@example.com",
        "enc-token-2", quota_total=15 * GB, quota_used=0)
    resp = client.get("/api/universe/files", cookies=ADMIN_COOKIES)
    assert "hidden-photo.jpg" in [f["file_name"] for f in resp.json()]


def test_disconnect_unknown_account_is_404():
    resp = client.post("/api/universe/accounts/no-such-id/disconnect",
                       cookies=ADMIN_COOKIES)
    assert resp.status_code == 404


def test_upload_rejects_empty_and_oversize_files(monkeypatch):
    _admin_account("limits-a@example.com")
    _fake_drive(monkeypatch)
    resp = client.post("/api/universe/upload", cookies=ADMIN_COOKIES,
                       files={"file": ("empty.jpg", b"", "image/jpeg")})
    assert resp.status_code == 400
    big = b"x" * (250 * 1024 * 1024 + 1)
    resp = client.post("/api/universe/upload", cookies=ADMIN_COOKIES,
                       files={"file": ("huge.bin", big,
                                       "application/octet-stream")})
    assert resp.status_code == 400
