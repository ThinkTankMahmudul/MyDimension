"""Owner data recovery: orphan-row adoption + diagnostics.

Live finding (2026-12-05): the owner's Dashboard/My Journal showed 0
entries and /api/entries returned [] while the My Universe pool was
intact — the known Nov 25 entry was invisible to the owner account.
Entries are scoped by user_id and backfill only adopted NULL rows,
so a row pointing at a non-existent user id (orphan) stays invisible
to everyone. Backfill now adopts orphans too (never a real other
user's rows), and GET /api/admin/diagnostics (owner only, counts
only, no content) shows where rows actually live.
"""
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.security import SESSION_COOKIE, create_session_token  # noqa: E402
from app.main import app  # noqa: E402
from app.services.database_manager import db_manager  # noqa: E402

client = TestClient(app, raise_server_exceptions=False)


def _seed_entry(entry_id, user_id):
    db_manager._entries[entry_id] = {
        "id": entry_id, "title": "Seed", "content": "SECRET-BODY-TEXT",
        "mood": "happy", "tags": [], "summary": "", "theme": "default",
        "user_id": user_id,
    }


def test_backfill_adopts_null_and_orphan_but_not_other_users():
    # Name must match OWNER_NAME: the shared in-memory DB persists
    # across test files, and other tests assert the owner greeting.
    owner = db_manager.create_user("Mahmudul Hasan Walid",
                                   settings.admin_email, "hash")
    db_manager.set_user_verified(settings.admin_email)
    other = db_manager.create_user("Other", "other@example.com", "hash")
    db_manager.set_user_verified("other@example.com")
    orphan_id = str(uuid.uuid4())
    _seed_entry("e-null", None)
    _seed_entry("e-orphan", orphan_id)
    _seed_entry("e-other", str(other["id"]))
    _seed_entry("e-owner", str(owner["id"]))

    db_manager.backfill_user_id(str(owner["id"]))

    assert db_manager._entries["e-null"]["user_id"] == str(owner["id"])
    assert db_manager._entries["e-orphan"]["user_id"] == str(owner["id"])
    assert db_manager._entries["e-other"]["user_id"] == str(other["id"])
    assert db_manager._entries["e-owner"]["user_id"] == str(owner["id"])


def test_diagnostics_owner_only_and_counts():
    resp = client.get("/api/admin/diagnostics")
    assert resp.status_code == 401

    other_cookie = {SESSION_COOKIE: create_session_token("other@example.com")}
    resp = client.get("/api/admin/diagnostics", cookies=other_cookie)
    assert resp.status_code == 403

    owner_cookie = {SESSION_COOKIE: create_session_token(settings.admin_email)}
    resp = client.get("/api/admin/diagnostics", cookies=owner_cookie)
    assert resp.status_code == 200
    data = resp.json()
    assert data["tables"]["diary_entries"] >= 4
    emails = {u["email"] for u in data["users"]}
    assert settings.admin_email in emails
    assert "other@example.com" in emails
    # Entry metadata for identification, but never body text.
    assert data["entries"]
    assert all("title" in e and "owner_email" in e for e in data["entries"])
    assert "SECRET-BODY-TEXT" not in resp.text
