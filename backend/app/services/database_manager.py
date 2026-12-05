"""Database access: PostgreSQL in production, in-memory dev fallback.

Production path: managed PostgreSQL (Neon) via ``psycopg`` with
parameterized queries (``%s`` placeholders) -- never string-formatted SQL.
Schema is created from ``migrations/schema.sql`` on startup when a
``DATABASE_URL`` is configured.

Dev fallback: when ``DATABASE_URL`` is unset the app still starts with a
simple in-memory store, clearly labelled as such. Data in the fallback
is lost on restart and it must NEVER be presented as production
persistence. This exists only so the app and its tests can run locally
without a real database.

Multi-user scoping: entries, moods and media rows carry a ``user_id``.
Every read/write method accepts an optional ``user_id``; when given,
only that user's rows are visible or touched. ``user_id=None`` keeps
the old unscoped behaviour (used by tests / internal callers that do
not act for a specific user).
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..core.config import settings
from ..models.models import DiaryEntry, MediaFile

logger = logging.getLogger("mydimension.db")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalise_email(email: str) -> str:
    """Emails are always stored and looked up lower-cased."""
    return (email or "").strip().lower()


class DatabaseManager:
    """Owns all persistence for users, verification codes, entries, media and moods."""

    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = database_url if database_url is not None else settings.database_url
        # DEV FALLBACK ONLY: plain dicts, lost on restart.
        self._entries: dict[str, dict] = {}
        self._media: dict[str, dict] = {}
        self._moods: list[dict] = []
        self._settings: dict[str, str] = {}
        self._users: dict[str, dict] = {}  # keyed by lower-cased email
        self._codes: dict[str, dict] = {}  # keyed by code id
        self._drive_tokens: dict[str, str] = {}  # user_id -> encrypted refresh token
        # My Universe pool (dev fallback only).
        self._storage_accounts: dict[str, dict] = {}  # id -> account row
        self._universe_files: dict[str, dict] = {}  # id -> file row

    @property
    def using_postgres(self) -> bool:
        return bool(self.database_url)

    @property
    def is_dev_fallback(self) -> bool:
        """True when running on the in-memory store (not production)."""
        return not self.using_postgres

    # -- connections / schema -------------------------------------------
    def _connect(self):
        """Open a PostgreSQL connection (psycopg is imported lazily)."""
        import psycopg  # only needed when DATABASE_URL is set
        return psycopg.connect(self.database_url, autocommit=True)

    def init_schema(self) -> None:
        """Create tables from migrations/schema.sql (PostgreSQL only).

        The schema file is idempotent (CREATE TABLE IF NOT EXISTS /
        ADD COLUMN IF NOT EXISTS), so this is safe on a live database
        that already has data.

        Statements run one at a time: a single failed statement (e.g. an
        index on a column an older table does not have yet) must not abort
        the rest of the migration.
        """
        if not self.using_postgres:
            logger.info("Dev fallback store: no schema to create.")
            return
        schema_path = Path(__file__).resolve().parents[3] / "migrations" / "schema.sql"
        try:
            sql = schema_path.read_text(encoding="utf-8")
            # Drop full-line comments first: some contain ';' (e.g. "-- ...;
            # display ..."), which would corrupt a naive split on ';'.
            sql = "\n".join(
                line for line in sql.splitlines()
                if not line.strip().startswith("--")
            )
            statements = [s.strip() for s in sql.split(";") if s.strip()]
            with self._connect() as conn, conn.cursor() as cur:
                for stmt in statements:
                    try:
                        cur.execute(stmt)
                    except Exception as exc:  # one bad statement: log, continue
                        logger.warning("Schema statement skipped: %s (%s)", stmt[:80], exc)
            logger.info("PostgreSQL schema initialised.")
        except Exception as exc:  # never crash startup on a DB problem
            logger.warning("Could not initialise PostgreSQL schema: %s", exc)

    # -- users ------------------------------------------------------------
    def create_user(self, name: str, email: str, password_hash: str) -> dict:
        """Create a user row (email is stored lower-cased). Returns the row dict."""
        email = _normalise_email(email)
        user_id = str(uuid.uuid4())
        created_at = _utcnow()
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (id, name, email, password_hash, is_verified,"
                    " created_at) VALUES (%s, %s, %s, %s, FALSE, %s)",
                    (user_id, name, email, password_hash, created_at),
                )
        else:
            self._users[email] = {
                "id": user_id, "name": name, "email": email,
                "password_hash": password_hash, "is_verified": False,
                "created_at": created_at,
            }
        return self.get_user_by_email(email) or {
            "id": user_id, "name": name, "email": email,
            "password_hash": password_hash, "is_verified": False,
            "created_at": created_at,
        }

    def get_user_by_email(self, email: str) -> dict | None:
        email = _normalise_email(email)
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT id, name, email, password_hash, is_verified,"
                            " created_at FROM users WHERE email = %s", (email,))
                row = cur.fetchone()
            return self._row_to_user(row) if row else None
        user = self._users.get(email)
        return dict(user) if user else None

    def get_user_by_id(self, user_id: str) -> dict | None:
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT id, name, email, password_hash, is_verified,"
                            " created_at FROM users WHERE id = %s", (user_id,))
                row = cur.fetchone()
            return self._row_to_user(row) if row else None
        for user in self._users.values():
            if user["id"] == str(user_id):
                return dict(user)
        return None

    def set_user_verified(self, email: str) -> dict | None:
        """Mark the user verified. Returns the updated row, or None."""
        email = _normalise_email(email)
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("UPDATE users SET is_verified = TRUE WHERE email = %s",
                            (email,))
        elif email in self._users:
            self._users[email]["is_verified"] = True
        return self.get_user_by_email(email)

    def update_user(self, email: str, name: str | None = None,
                    password_hash: str | None = None) -> dict | None:
        """Update a user's name and/or password hash. Returns the row, or None."""
        email = _normalise_email(email)
        if self.using_postgres:
            sets, params = [], []
            if name is not None:
                sets.append("name = %s")
                params.append(name)
            if password_hash is not None:
                sets.append("password_hash = %s")
                params.append(password_hash)
            if not sets:
                return self.get_user_by_email(email)
            params.append(email)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(f"UPDATE users SET {', '.join(sets)} WHERE email = %s",
                            params)
        elif email in self._users:
            if name is not None:
                self._users[email]["name"] = name
            if password_hash is not None:
                self._users[email]["password_hash"] = password_hash
        return self.get_user_by_email(email)

    def update_user_password(self, email: str, password_hash: str) -> dict | None:
        """Update only the user's password hash. Returns the row, or None."""
        return self.update_user(email, password_hash=password_hash)

    def backfill_user_id(self, owner_id: str) -> None:
        """Give pre-multi-user rows (user_id NULL) to the owner, once.

        Also adopts orphan rows whose user_id points at no existing
        user (e.g. the owner row was recreated with a new id) — such
        rows are invisible to everyone otherwise. Rows belonging to a
        real other user are never touched. Idempotent, so it is safe
        to run on every owner sign-in.
        """
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                for table in ("diary_entries", "mood_records", "memory_files"):
                    cur.execute(
                        f"UPDATE {table} SET user_id = %s "
                        "WHERE user_id IS NULL "
                        "OR user_id NOT IN (SELECT id FROM users)",
                        (owner_id,),
                    )
        else:
            known_ids = {str(u["id"]) for u in self._users.values()}
            for row in self._entries.values():
                if row.get("user_id") is None or str(row["user_id"]) not in known_ids:
                    row["user_id"] = owner_id
            for row in self._media.values():
                if row.get("user_id") is None or str(row["user_id"]) not in known_ids:
                    row["user_id"] = owner_id
            for record in self._moods:
                if record.get("user_id") is None or str(record["user_id"]) not in known_ids:
                    record["user_id"] = owner_id

    def diagnostics(self) -> dict:
        """Owner-only counts for data-visibility diagnosis (no content)."""
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT id, email, is_verified, created_at FROM users "
                    "ORDER BY created_at")
                users = [{"id": str(r[0]), "email": r[1],
                          "is_verified": bool(r[2]),
                          "created_at": r[3].isoformat() if r[3] else None}
                         for r in cur.fetchall()]
                tables = {}
                for table in ("diary_entries", "mood_records", "memory_files",
                              "storage_accounts", "universe_files"):
                    cur.execute(f"SELECT COUNT(*) FROM {table}")
                    tables[table] = cur.fetchone()[0]
                cur.execute(
                    "SELECT user_id, COUNT(*) FROM diary_entries "
                    "GROUP BY user_id")
                entries_by_user = [
                    {"user_id": str(r[0]) if r[0] else None, "count": r[1]}
                    for r in cur.fetchall()]
                # Entry metadata (never body text) so the owner can
                # identify rows during a security/data investigation.
                cur.execute(
                    "SELECT e.id, e.title, e.mood, e.created_at, "
                    "e.updated_at, u.email FROM diary_entries e "
                    "LEFT JOIN users u ON u.id = e.user_id "
                    "ORDER BY e.created_at")
                entries = [{"id": str(r[0]), "title": r[1], "mood": r[2],
                            "created_at": r[3].isoformat() if r[3] else None,
                            "updated_at": r[4].isoformat() if r[4] else None,
                            "owner_email": r[5]}
                           for r in cur.fetchall()]
            return {"users": users, "tables": tables,
                    "entries_by_user": entries_by_user, "entries": entries}
        return {
            "users": [{"id": str(u["id"]), "email": u["email"],
                       "is_verified": bool(u["is_verified"]),
                       "created_at": None}
                      for u in self._users.values()],
            "tables": {"diary_entries": len(self._entries),
                       "mood_records": len(self._moods),
                       "memory_files": len(self._media),
                       "storage_accounts": len(self._storage_accounts),
                       "universe_files": len(self._universe_files)},
            "entries_by_user": [
                {"user_id": uid, "count": sum(
                    1 for e in self._entries.values()
                    if (str(e["user_id"]) if e.get("user_id") else None) == uid)}
                for uid in {str(e["user_id"]) if e.get("user_id") else None
                            for e in self._entries.values()}],
            "entries": [
                {"id": str(e["id"]), "title": e.get("title"),
                 "mood": e.get("mood"), "created_at": None,
                 "updated_at": None,
                 "owner_email": next(
                     (u["email"] for u in self._users.values()
                      if str(u["id"]) == str(e.get("user_id"))), None)}
                for e in self._entries.values()],
        }

    # -- email verification / password-reset codes ----------------------
    def create_verification_code(self, email: str, code_hash: str,
                                 expires_at: datetime,
                                 purpose: str = "verify") -> dict:
        """Store a hashed code. ``purpose`` is 'verify' (sign-up) or
        'reset' (password reset) — the two kinds never mix. Returns the
        row dict."""
        email = _normalise_email(email)
        code_id = str(uuid.uuid4())
        created_at = _utcnow()
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO email_verification_codes"
                    " (id, email, code_hash, purpose, expires_at, attempts, created_at)"
                    " VALUES (%s, %s, %s, %s, %s, 0, %s)",
                    (code_id, email, code_hash, purpose, expires_at, created_at),
                )
        else:
            self._codes[code_id] = {
                "id": code_id, "email": email, "code_hash": code_hash,
                "purpose": purpose, "expires_at": expires_at, "attempts": 0,
                "created_at": created_at,
            }
        return self._codes.get(code_id) or {
            "id": code_id, "email": email, "code_hash": code_hash,
            "purpose": purpose, "expires_at": expires_at, "attempts": 0,
            "created_at": created_at,
        }

    def get_latest_verification_code(self, email: str,
                                     purpose: str | None = None) -> dict | None:
        """The newest code for *email* (any expiry — callers check it).

        With ``purpose`` set, only codes of that purpose are returned,
        so a sign-up code is never accepted as a reset code (or the
        reverse). Without it, the newest code of any purpose is returned
        (the pre-reset behaviour)."""
        email = _normalise_email(email)
        if self.using_postgres:
            query = (
                "SELECT id, email, code_hash, purpose, expires_at, attempts, created_at"
                " FROM email_verification_codes WHERE email = %s"
            )
            params: list = [email]
            if purpose is not None:
                query += " AND purpose = %s"
                params.append(purpose)
            query += " ORDER BY created_at DESC LIMIT 1"
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            return self._row_to_code(row) if row else None
        codes = [c for c in self._codes.values()
                 if c["email"] == email
                 and (purpose is None or c.get("purpose", "verify") == purpose)]
        if not codes:
            return None
        return dict(max(codes, key=lambda c: c["created_at"]))

    def increment_code_attempts(self, code_id: str) -> dict | None:
        """Add one failed attempt to a code. Returns the row, or None."""
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("UPDATE email_verification_codes SET attempts = attempts + 1"
                            " WHERE id = %s", (code_id,))
                cur.execute("SELECT id, email, code_hash, purpose, expires_at, attempts, created_at"
                            " FROM email_verification_codes WHERE id = %s", (code_id,))
                row = cur.fetchone()
            return self._row_to_code(row) if row else None
        code = self._codes.get(code_id)
        if code is None:
            return None
        code["attempts"] = code.get("attempts", 0) + 1
        return dict(code)

    def delete_verification_codes(self, email: str,
                                  purpose: str | None = None) -> None:
        """Delete codes for *email* (used after a successful verification
        or password reset). With ``purpose`` set, only codes of that
        purpose are deleted."""
        email = _normalise_email(email)
        if self.using_postgres:
            query = "DELETE FROM email_verification_codes WHERE email = %s"
            params: list = [email]
            if purpose is not None:
                query += " AND purpose = %s"
                params.append(purpose)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
        else:
            for code_id in [k for k, c in self._codes.items()
                            if c["email"] == email
                            and (purpose is None
                                 or c.get("purpose", "verify") == purpose)]:
                del self._codes[code_id]

    def count_recent_codes(self, email: str, since: datetime,
                           purpose: str | None = None) -> int:
        """How many codes were created for *email* at/after *since*
        (optionally only of one ``purpose``)."""
        email = _normalise_email(email)
        if self.using_postgres:
            query = ("SELECT COUNT(*) FROM email_verification_codes"
                     " WHERE email = %s AND created_at >= %s")
            params: list = [email, since]
            if purpose is not None:
                query += " AND purpose = %s"
                params.append(purpose)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            return int(row[0]) if row else 0
        return sum(1 for c in self._codes.values()
                   if c["email"] == email and c["created_at"] >= since
                   and (purpose is None
                        or c.get("purpose", "verify") == purpose))

    # -- entries ---------------------------------------------------------
    def _matches_user(self, stored_user_id: str | None, user_id: str | None) -> bool:
        """Dev-fallback ownership check. ``user_id=None`` means unscoped.

        A legacy row with ``user_id`` NULL belongs to the owner, so it
        matches the owner's id (after backfill there are no NULL rows).
        """
        if user_id is None:
            return True
        if stored_user_id is None:
            owner = self._users.get(_normalise_email(settings.admin_email))
            return owner is not None and owner["id"] == str(user_id)
        return str(stored_user_id) == str(user_id)

    def create_entry(self, entry: DiaryEntry, user_id: str | None = None) -> DiaryEntry:
        entry.user_id = user_id if user_id is not None else entry.user_id
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO diary_entries (id, title, content, mood, tags, summary,"
                    " theme, user_id, created_at, updated_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (entry.id, entry.title, entry.content, entry.mood, entry.tags,
                     entry.summary, entry.theme, entry.user_id, entry.created_at,
                     entry.updated_at),
                )
        else:
            self._entries[entry.id] = entry.to_dict()
        return entry

    def get_entry(self, entry_id: str, user_id: str | None = None) -> DiaryEntry | None:
        if self.using_postgres:
            query = ("SELECT id, title, content, mood, tags, summary, theme, user_id,"
                     " created_at, updated_at FROM diary_entries WHERE id = %s")
            params: list = [entry_id]
            if user_id is not None:
                query += " AND user_id = %s"
                params.append(user_id)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            return self._row_to_entry(row) if row else None
        data = self._entries.get(entry_id)
        if data is None or not self._matches_user(data.get("user_id"), user_id):
            return None
        return DiaryEntry.from_dict(data)

    def list_entries(self, search: str | None = None, mood: str | None = None,
                     limit: int = 100, user_id: str | None = None) -> list[DiaryEntry]:
        if self.using_postgres:
            query = ("SELECT id, title, content, mood, tags, summary, theme, user_id,"
                     " created_at, updated_at FROM diary_entries WHERE 1=1")
            params: list = []
            if user_id is not None:
                query += " AND user_id = %s"
                params.append(user_id)
            if search:
                query += " AND (title ILIKE %s OR content ILIKE %s)"
                params += [f"%{search}%", f"%{search}%"]
            if mood:
                query += " AND mood = %s"
                params.append(mood)
            query += " ORDER BY created_at DESC LIMIT %s"
            params.append(limit)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                return [self._row_to_entry(r) for r in cur.fetchall()]
        entries = [DiaryEntry.from_dict(d) for d in self._entries.values()
                   if self._matches_user(d.get("user_id"), user_id)]
        if search:
            needle = search.lower()
            entries = [e for e in entries
                       if needle in e.title.lower() or needle in e.content.lower()]
        if mood:
            entries = [e for e in entries if e.mood == mood]
        entries.sort(key=lambda e: e.created_at, reverse=True)
        return entries[:limit]

    def update_entry(self, entry: DiaryEntry, user_id: str | None = None) -> DiaryEntry | None:
        entry.touch()
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                if user_id is not None:
                    cur.execute(
                        "UPDATE diary_entries SET title=%s, content=%s, mood=%s, tags=%s,"
                        " summary=%s, theme=%s, user_id=%s, updated_at=%s WHERE id=%s AND user_id=%s",
                        (entry.title, entry.content, entry.mood, entry.tags,
                         entry.summary, entry.theme, entry.user_id or user_id,
                         entry.updated_at, entry.id, user_id),
                    )
                else:
                    cur.execute(
                        "UPDATE diary_entries SET title=%s, content=%s, mood=%s, tags=%s,"
                        " summary=%s, theme=%s, user_id=%s, updated_at=%s WHERE id=%s",
                        (entry.title, entry.content, entry.mood, entry.tags,
                         entry.summary, entry.theme, entry.user_id,
                         entry.updated_at, entry.id),
                    )
                if cur.rowcount == 0:
                    return None
        elif entry.id not in self._entries:
            return None
        elif not self._matches_user(self._entries[entry.id].get("user_id"), user_id):
            return None
        else:
            if user_id is not None:
                entry.user_id = user_id
            self._entries[entry.id] = entry.to_dict()
        return entry

    def delete_entry(self, entry_id: str, user_id: str | None = None) -> bool:
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                if user_id is not None:
                    cur.execute("DELETE FROM diary_entries WHERE id = %s AND user_id = %s",
                                (entry_id, user_id))
                else:
                    cur.execute("DELETE FROM diary_entries WHERE id = %s", (entry_id,))
                return cur.rowcount > 0
        data = self._entries.get(entry_id)
        if data is None or not self._matches_user(data.get("user_id"), user_id):
            return False
        del self._entries[entry_id]
        return True

    # -- media -----------------------------------------------------------
    def create_media(self, media: MediaFile, user_id: str | None = None) -> MediaFile:
        media.user_id = user_id if user_id is not None else media.user_id
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO memory_files (id, entry_id, media_type, drive_file_id,"
                    " file_name, mime_type, file_size, caption, transcript, user_id, created_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (media.id, media.entry_id, media.media_type, media.drive_file_id,
                     media.file_name, media.mime_type, media.file_size,
                     media.caption, media.transcript, media.user_id, media.created_at),
                )
        else:
            self._media[media.id] = media.to_dict()
        return media

    def list_media(self, media_type: str | None = None,
                   user_id: str | None = None,
                   entry_id: str | None = None) -> list[MediaFile]:
        if self.using_postgres:
            query = ("SELECT id, entry_id, media_type, drive_file_id, file_name,"
                     " mime_type, file_size, caption, transcript, user_id, created_at"
                     " FROM memory_files")
            params: list = []
            clauses = []
            if media_type:
                clauses.append("media_type = %s")
                params.append(media_type)
            if user_id is not None:
                clauses.append("user_id = %s")
                params.append(user_id)
            if entry_id:
                clauses.append("entry_id = %s")
                params.append(entry_id)
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY created_at DESC"
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                return [self._row_to_media(r) for r in cur.fetchall()]
        items = [self._row_to_media_dict(d) for d in self._media.values()
                 if self._matches_user(d.get("user_id"), user_id)]
        if media_type:
            items = [m for m in items if m.media_type == media_type]
        if entry_id:
            items = [m for m in items if str(m.entry_id or "") == str(entry_id)]
        items.sort(key=lambda m: m.created_at, reverse=True)
        return items

    def get_media(self, media_id: str, user_id: str | None = None) -> MediaFile | None:
        if self.using_postgres:
            query = ("SELECT id, entry_id, media_type, drive_file_id, file_name,"
                     " mime_type, file_size, caption, transcript, user_id, created_at"
                     " FROM memory_files WHERE id = %s")
            params: list = [media_id]
            if user_id is not None:
                query += " AND user_id = %s"
                params.append(user_id)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            return self._row_to_media(row) if row else None
        data = self._media.get(media_id)
        if data is None or not self._matches_user(data.get("user_id"), user_id):
            return None
        return self._row_to_media_dict(data)

    def delete_media(self, media_id: str, user_id: str | None = None) -> MediaFile | None:
        media = self.get_media(media_id, user_id=user_id)
        if media is None:
            return None
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                if user_id is not None:
                    cur.execute("DELETE FROM memory_files WHERE id = %s AND user_id = %s",
                                (media_id, user_id))
                else:
                    cur.execute("DELETE FROM memory_files WHERE id = %s", (media_id,))
        else:
            self._media.pop(media_id, None)
        return media

    # -- owner settings (key/value, e.g. the password hash) --------------
    def get_setting(self, key: str) -> str | None:
        """Return the value for *key* from ``auth_settings``, else ``None``."""
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT value FROM auth_settings WHERE key = %s", (key,))
                row = cur.fetchone()
            return row[0] if row else None
        return self._settings.get(key)

    def set_setting(self, key: str, value: str) -> None:
        """Upsert *key* in ``auth_settings`` (PostgreSQL or dev fallback)."""
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO auth_settings (key, value, updated_at)"
                    " VALUES (%s, %s, now())"
                    " ON CONFLICT (key) DO UPDATE"
                    " SET value = EXCLUDED.value, updated_at = now()",
                    (key, value),
                )
        else:
            self._settings[key] = value

    def get_password_hash(self) -> str | None:
        """The stored password hash, or ``None`` if no password is set."""
        return self.get_setting("password_hash")

    def set_password_hash(self, password_hash: str) -> None:
        self.set_setting("password_hash", password_hash)

    # -- per-user Drive tokens --------------------------------------------
    def save_drive_token(self, user_id: str, refresh_token_enc: str) -> None:
        """Upsert one user's encrypted Drive refresh token."""
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO drive_tokens (user_id, refresh_token_enc, updated_at)"
                    " VALUES (%s, %s, now())"
                    " ON CONFLICT (user_id) DO UPDATE"
                    " SET refresh_token_enc = EXCLUDED.refresh_token_enc,"
                    " updated_at = now()",
                    (user_id, refresh_token_enc),
                )
        else:
            self._drive_tokens[user_id] = refresh_token_enc

    def get_drive_token(self, user_id: str) -> str | None:
        """The user's encrypted Drive refresh token, or ``None``."""
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("SELECT refresh_token_enc FROM drive_tokens"
                            " WHERE user_id = %s", (user_id,))
                row = cur.fetchone()
            return row[0] if row else None
        return self._drive_tokens.get(user_id)

    def delete_drive_token(self, user_id: str) -> None:
        """Remove one user's Drive connection (disconnect)."""
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM drive_tokens WHERE user_id = %s",
                            (user_id,))
        else:
            self._drive_tokens.pop(user_id, None)

    # -- My Universe: storage accounts (one Drive/OneDrive per pool) -----
    # Rows are scoped by pool_id: the admin pool ("admin") is shared by
    # every admin email; a regular user's pool_id is their own user id.
    # The encrypted refresh token is stored but NEVER returned by the
    # list/get helpers below — only get_storage_account_token() reads it.
    def upsert_storage_account(self, pool_id: str, provider: str,
                               account_email: str, refresh_token_enc: str,
                               quota_total: int = 0, quota_used: int = 0,
                               label: str | None = None) -> dict:
        """Connect (or reconnect) one account in a pool. Reconnecting
        the same provider+email reuses the row, so files uploaded
        before a disconnect become visible again automatically."""
        account_email = _normalise_email(account_email)
        now = _utcnow()
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO storage_accounts"
                    " (pool_id, provider, account_email, label, refresh_token_enc,"
                    "  quota_total, quota_used, status, last_checked_at, updated_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, 'connected', %s, %s)"
                    " ON CONFLICT (pool_id, provider, account_email) DO UPDATE"
                    " SET label = EXCLUDED.label,"
                    "     refresh_token_enc = EXCLUDED.refresh_token_enc,"
                    "     quota_total = EXCLUDED.quota_total,"
                    "     quota_used = EXCLUDED.quota_used,"
                    "     status = 'connected',"
                    "     last_checked_at = EXCLUDED.last_checked_at,"
                    "     updated_at = EXCLUDED.updated_at"
                    " RETURNING id",
                    (pool_id, provider, account_email,
                     label or account_email, refresh_token_enc,
                     int(quota_total or 0), int(quota_used or 0), now, now),
                )
                account_id = str(cur.fetchone()[0])
            return self.get_storage_account(account_id) or {}
        for row in self._storage_accounts.values():
            if (row["pool_id"] == pool_id and row["provider"] == provider
                    and row["account_email"] == account_email):
                row.update({"label": label or account_email,
                            "refresh_token_enc": refresh_token_enc,
                            "quota_total": int(quota_total or 0),
                            "quota_used": int(quota_used or 0),
                            "status": "connected", "last_checked_at": now})
                return self._public_account(row)
        account_id = str(uuid.uuid4())
        row = {"id": account_id, "pool_id": pool_id, "provider": provider,
               "account_email": account_email, "label": label or account_email,
               "refresh_token_enc": refresh_token_enc,
               "quota_total": int(quota_total or 0),
               "quota_used": int(quota_used or 0),
               "status": "connected", "last_checked_at": now,
               "created_at": now}
        self._storage_accounts[account_id] = row
        return self._public_account(row)

    @staticmethod
    def _public_account(row: dict) -> dict:
        """Account dict safe for API responses (no refresh token)."""
        return {k: v for k, v in row.items() if k != "refresh_token_enc"}

    @staticmethod
    def _row_to_account(row) -> dict:
        keys = ("id", "pool_id", "provider", "account_email", "label",
                "refresh_token_enc", "quota_total", "quota_used", "status",
                "last_checked_at", "created_at")
        data = dict(zip(keys, row))
        data["id"] = str(data["id"])
        return data

    def list_storage_accounts(self, pool_id: str) -> list[dict]:
        """Accounts in a pool, newest first — without refresh tokens."""
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT id, pool_id, provider, account_email, label,"
                    " refresh_token_enc, quota_total, quota_used, status,"
                    " last_checked_at, created_at FROM storage_accounts"
                    " WHERE pool_id = %s ORDER BY created_at",
                    (pool_id,))
                return [self._public_account(self._row_to_account(r))
                        for r in cur.fetchall()]
        rows = [r for r in self._storage_accounts.values()
                if r["pool_id"] == pool_id]
        rows.sort(key=lambda r: r["created_at"])
        return [self._public_account(r) for r in rows]

    def get_storage_account(self, account_id: str,
                            pool_id: str | None = None) -> dict | None:
        """One account (no token). ``pool_id`` scopes the lookup."""
        if self.using_postgres:
            query = ("SELECT id, pool_id, provider, account_email, label,"
                     " refresh_token_enc, quota_total, quota_used, status,"
                     " last_checked_at, created_at FROM storage_accounts"
                     " WHERE id = %s")
            params: list = [account_id]
            if pool_id is not None:
                query += " AND pool_id = %s"
                params.append(pool_id)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            return self._public_account(self._row_to_account(row)) if row else None
        row = self._storage_accounts.get(str(account_id))
        if row is None or (pool_id is not None and row["pool_id"] != pool_id):
            return None
        return self._public_account(row)

    def get_storage_account_token(self, account_id: str,
                                  pool_id: str | None = None) -> str | None:
        """The account's encrypted refresh token (internal use only)."""
        if self.using_postgres:
            query = "SELECT refresh_token_enc FROM storage_accounts WHERE id = %s"
            params: list = [account_id]
            if pool_id is not None:
                query += " AND pool_id = %s"
                params.append(pool_id)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            return row[0] if row else None
        row = self._storage_accounts.get(str(account_id))
        if row is None or (pool_id is not None and row["pool_id"] != pool_id):
            return None
        return row.get("refresh_token_enc") or None

    def set_storage_account_status(self, account_id: str, status: str,
                                   quota_total: int | None = None,
                                   quota_used: int | None = None,
                                   clear_token: bool = False) -> dict | None:
        """Update status (and optionally quota). Disconnect clears the
        token so a reconnect must go through provider consent again;
        the account row and its files stay, so reconnect restores them."""
        if self.using_postgres:
            sets, params = ["status = %s"], [status]
            if quota_total is not None:
                sets.append("quota_total = %s")
                params.append(int(quota_total))
            if quota_used is not None:
                sets.append("quota_used = %s")
                params.append(int(quota_used))
            if clear_token:
                sets.append("refresh_token_enc = ''")
            sets.append("updated_at = now()")
            params.append(account_id)
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    f"UPDATE storage_accounts SET {', '.join(sets)} WHERE id = %s",
                    params)
        else:
            row = self._storage_accounts.get(str(account_id))
            if row is None:
                return None
            row["status"] = status
            if quota_total is not None:
                row["quota_total"] = int(quota_total)
            if quota_used is not None:
                row["quota_used"] = int(quota_used)
            if clear_token:
                row["refresh_token_enc"] = ""
        return self.get_storage_account(account_id)

    # -- My Universe: files ------------------------------------------------
    def create_universe_file(self, pool_id: str, provider: str,
                             remote_file_id: str, file_name: str,
                             mime_type: str, kind: str, file_size: int,
                             storage_account_id: str | None = None) -> dict:
        file_id = str(uuid.uuid4())
        created_at = _utcnow()
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO universe_files"
                    " (id, pool_id, storage_account_id, provider, remote_file_id,"
                    "  file_name, mime_type, kind, file_size, created_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (file_id, pool_id, storage_account_id, provider,
                     remote_file_id, file_name, mime_type, kind,
                     int(file_size or 0), created_at),
                )
        else:
            self._universe_files[file_id] = {
                "id": file_id, "pool_id": pool_id,
                "storage_account_id": storage_account_id, "provider": provider,
                "remote_file_id": remote_file_id, "file_name": file_name,
                "mime_type": mime_type, "kind": kind,
                "file_size": int(file_size or 0), "created_at": created_at,
            }
        return self.get_universe_file(file_id, pool_id) or {
            "id": file_id, "pool_id": pool_id,
            "storage_account_id": storage_account_id, "provider": provider,
            "remote_file_id": remote_file_id, "file_name": file_name,
            "mime_type": mime_type, "kind": kind,
            "file_size": int(file_size or 0), "created_at": created_at,
        }

    def list_universe_files(self, pool_id: str, kind: str | None = None,
                            connected_account_ids: set[str] | None = None
                            ) -> list[dict]:
        """Files in a pool, newest first. When ``connected_account_ids``
        is given, files of disconnected accounts are hidden (disconnect
        hides, never deletes)."""
        if self.using_postgres:
            query = ("SELECT id, pool_id, storage_account_id, provider,"
                     " remote_file_id, file_name, mime_type, kind, file_size,"
                     " created_at FROM universe_files WHERE pool_id = %s")
            params: list = [pool_id]
            if kind:
                query += " AND kind = %s"
                params.append(kind)
            query += " ORDER BY created_at DESC"
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(query, params)
                rows = [self._row_to_universe_file(r) for r in cur.fetchall()]
        else:
            rows = [dict(r) for r in self._universe_files.values()
                    if r["pool_id"] == pool_id
                    and (kind is None or r["kind"] == kind)]
            rows.sort(key=lambda r: r["created_at"], reverse=True)
        if connected_account_ids is not None:
            rows = [r for r in rows
                    if r.get("storage_account_id") is None
                    or str(r["storage_account_id"]) in connected_account_ids]
        return rows

    def get_universe_file(self, file_id: str, pool_id: str) -> dict | None:
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT id, pool_id, storage_account_id, provider,"
                    " remote_file_id, file_name, mime_type, kind, file_size,"
                    " created_at FROM universe_files WHERE id = %s AND pool_id = %s",
                    (file_id, pool_id))
                row = cur.fetchone()
            return self._row_to_universe_file(row) if row else None
        row = self._universe_files.get(str(file_id))
        if row is None or row["pool_id"] != pool_id:
            return None
        return dict(row)

    def delete_universe_file(self, file_id: str, pool_id: str) -> dict | None:
        row = self.get_universe_file(file_id, pool_id)
        if row is None:
            return None
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM universe_files WHERE id = %s AND pool_id = %s",
                            (file_id, pool_id))
        else:
            self._universe_files.pop(str(file_id), None)
        return row

    @staticmethod
    def _row_to_universe_file(row) -> dict:
        keys = ("id", "pool_id", "storage_account_id", "provider",
                "remote_file_id", "file_name", "mime_type", "kind",
                "file_size", "created_at")
        data = dict(zip(keys, row))
        data["id"] = str(data["id"])
        if data["storage_account_id"] is not None:
            data["storage_account_id"] = str(data["storage_account_id"])
        return data

    # -- moods -----------------------------------------------------------
    def record_mood(self, mood: str, entry_id: str | None = None,
                    user_id: str | None = None) -> dict:
        record = {"mood": mood, "entry_id": entry_id, "user_id": user_id,
                  "recorded_at": _utcnow()}
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("INSERT INTO mood_records (id, entry_id, mood, user_id, recorded_at)"
                            " VALUES (%s, %s, %s, %s, %s)",
                            (str(uuid.uuid4()), entry_id, mood, user_id, record["recorded_at"]))
        else:
            self._moods.append(record)
        return record

    def mood_counts(self, user_id: str | None = None) -> list[dict]:
        # Fix A (2026-11-26): Insights must count the same diary entries
        # as the Dashboard (GET /api/entries), not the separate
        # mood_records table. mood_records can hold a mood check-in with
        # no diary entry, so counting it made Insights say "Total 1"
        # while the Dashboard (entries list) said "Total 0". Count only
        # moods stored on diary_entries, in both Postgres and the dev
        # fallback, so the two screens can never disagree.
        if self.using_postgres:
            with self._connect() as conn, conn.cursor() as cur:
                if user_id is not None:
                    cur.execute("SELECT mood, COUNT(*) FROM diary_entries"
                                " WHERE mood IS NOT NULL AND mood <> ''"
                                " AND user_id = %s GROUP BY mood ORDER BY COUNT(*) DESC",
                                (user_id,))
                else:
                    cur.execute("SELECT mood, COUNT(*) FROM diary_entries"
                                " WHERE mood IS NOT NULL AND mood <> ''"
                                " GROUP BY mood ORDER BY COUNT(*) DESC")
                return [{"mood": m, "count": c} for m, c in cur.fetchall()]
        counts: dict[str, int] = {}
        for entry in self._entries.values():
            if entry.get("mood") and self._matches_user(entry.get("user_id"), user_id):
                counts[entry["mood"]] = counts.get(entry["mood"], 0) + 1
        return [{"mood": m, "count": c} for m, c in sorted(counts.items(), key=lambda kv: -kv[1])]

    # -- row helpers ------------------------------------------------------
    @staticmethod
    def _row_to_user(row) -> dict:
        keys = ("id", "name", "email", "password_hash", "is_verified", "created_at")
        data = dict(zip(keys, row))
        data["id"] = str(data["id"])
        return data

    @staticmethod
    def _row_to_code(row) -> dict:
        keys = ("id", "email", "code_hash", "purpose", "expires_at", "attempts", "created_at")
        data = dict(zip(keys, row))
        data["id"] = str(data["id"])
        return data

    @staticmethod
    def _row_to_entry(row) -> DiaryEntry:
        keys = ("id", "title", "content", "mood", "tags", "summary", "theme",
                "user_id", "created_at", "updated_at")
        return DiaryEntry.from_dict(dict(zip(keys, row)))

    @staticmethod
    def _row_to_media(row) -> MediaFile:
        keys = ("id", "entry_id", "media_type", "drive_file_id", "file_name",
                "mime_type", "file_size", "caption", "transcript", "user_id", "created_at")
        data = dict(zip(keys, row))
        return MediaFile(drive_file_id=data["drive_file_id"], file_name=data["file_name"],
                         mime_type=data["mime_type"], media_type=data["media_type"],
                         file_size=data["file_size"] or 0, entry_id=data["entry_id"],
                         caption=data["caption"], transcript=data["transcript"],
                         media_id=data["id"], created_at=data["created_at"],
                         user_id=data.get("user_id"))

    @staticmethod
    def _row_to_media_dict(data: dict) -> MediaFile:
        created_at = data["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        return MediaFile(drive_file_id=data["drive_file_id"], file_name=data["file_name"],
                         mime_type=data["mime_type"], media_type=data["media_type"],
                         file_size=data["file_size"] or 0, entry_id=data["entry_id"],
                         caption=data.get("caption"), transcript=data.get("transcript"),
                         media_id=data["id"], created_at=created_at,
                         user_id=data.get("user_id"))


# One shared manager for the app lifetime, so the dev fallback store
# keeps entries between requests in the same process.
db_manager = DatabaseManager()
