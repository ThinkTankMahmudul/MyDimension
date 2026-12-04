"""Domain models for MyDimension.

OOP concept -- Classes and Objects + Encapsulation:
``DiaryEntry`` keeps its title/content in private attributes (``__title``,
``__content``) and exposes them only through properties. The setters
validate the data, so an entry can never hold an empty title or an
over-long body -- callers cannot bypass the rules by touching the
attributes directly (name mangling keeps them private to the class).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

MAX_TITLE_LENGTH = 200
MAX_CONTENT_LENGTH = 100_000

VALID_MOODS = {"happy", "calm", "grateful", "sad", "anxious", "tired", "excited", "angry",
               "stressed", "thoughtful"}  # spec §6.3 mood set (plus grateful/tired/anxious)

# Note themes (Google Keep-style): the entry's background in the detail
# view and the entry form. Unknown values fall back to "default" so a
# bad theme can never break rendering.
VALID_THEMES = {"default", "mint", "lavender", "peach", "sky", "rose", "sand", "forest",
                # Illustrated themes (SVG art in the app palette, right edge
                # of the note — pencil / river / garden / space).
                "pencil", "river", "garden", "space"}


def normalise_theme(value: str | None) -> str:
    """Return a valid theme id, defaulting to "default"."""
    return value if value in VALID_THEMES else "default"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class DiaryEntry:
    """One diary entry. Encapsulation: private fields + validating properties."""

    def __init__(self, title: str, content: str, mood: str | None = None,
                 entry_id: str | None = None, tags: list[str] | None = None,
                 created_at: datetime | None = None,
                 updated_at: datetime | None = None,
                 summary: str | None = None,
                 user_id: str | None = None,
                 theme: str | None = None) -> None:
        # IDs coming back from PostgreSQL are uuid.UUID objects; Pydantic v2
        # rejects them for `str` fields, so coerce to str here (and again in
        # to_dict) — otherwise the entry list 500s as soon as one row exists.
        self.id: str = str(entry_id) if entry_id is not None else str(uuid.uuid4())
        self.user_id: str | None = str(user_id) if user_id is not None else None
        self.__title = ""      # private: set through the property below
        self.__content = ""    # private: set through the property below
        self.title = title     # goes through the validating setter
        self.content = content
        self.mood = mood
        self.tags: list[str] = list(tags or [])
        self.summary = summary
        self.theme: str = normalise_theme(theme)
        now = _utcnow()
        self.created_at: datetime = created_at or now
        self.updated_at: datetime = updated_at or now

    # -- title: validated property (encapsulation) --
    @property
    def title(self) -> str:
        return self.__title

    @title.setter
    def title(self, value: str) -> None:
        value = (value or "").strip()
        if not value:
            raise ValueError("Title must not be empty.")
        if len(value) > MAX_TITLE_LENGTH:
            raise ValueError(f"Title must be at most {MAX_TITLE_LENGTH} characters.")
        self.__title = value

    # -- content: validated property (encapsulation) --
    @property
    def content(self) -> str:
        return self.__content

    @content.setter
    def content(self, value: str) -> None:
        value = value or ""
        if len(value) > MAX_CONTENT_LENGTH:
            raise ValueError(f"Content must be at most {MAX_CONTENT_LENGTH} characters.")
        self.__content = value

    def touch(self) -> None:
        """Refresh the updated timestamp (call after any edit)."""
        self.updated_at = _utcnow()

    def to_dict(self) -> dict:
        return {
            "id": str(self.id), "title": self.title, "content": self.content,
            "mood": self.mood, "tags": self.tags, "summary": self.summary,
            "theme": self.theme,
            "user_id": str(self.user_id) if self.user_id is not None else None,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DiaryEntry":
        def _parse(value):
            return datetime.fromisoformat(value) if isinstance(value, str) else value
        return cls(
            title=data["title"], content=data.get("content", ""),
            mood=data.get("mood"), entry_id=data.get("id"),
            tags=data.get("tags") or [],
            created_at=_parse(data.get("created_at")),
            updated_at=_parse(data.get("updated_at")),
            summary=data.get("summary"),
            user_id=data.get("user_id"),
            theme=normalise_theme(data.get("theme")),
        )


class MoodRecord:
    """One mood check-in, optionally linked to an entry."""

    def __init__(self, mood: str, entry_id: str | None = None,
                 note: str | None = None,
                 recorded_at: datetime | None = None) -> None:
        if mood not in VALID_MOODS:
            raise ValueError(f"Unknown mood: {mood!r}. Choose one of {sorted(VALID_MOODS)}.")
        self.mood = mood
        self.entry_id = str(entry_id) if entry_id is not None else None
        self.note = note
        self.recorded_at: datetime = recorded_at or _utcnow()

    def to_dict(self) -> dict:
        return {"mood": self.mood,
                "entry_id": str(self.entry_id) if self.entry_id is not None else None,
                "note": self.note,
                "recorded_at": self.recorded_at.isoformat()}


class MediaFile:
    """Metadata for one photo/audio file stored in Google Drive.

    Only the Drive file ID (a reference) is kept here / in PostgreSQL;
    the actual file lives in the owner's Google Drive.
    Encapsulation: the Drive file id is private and read-only.
    """

    def __init__(self, drive_file_id: str, file_name: str, mime_type: str,
                 media_type: str, file_size: int = 0,
                 entry_id: str | None = None, caption: str | None = None,
                 transcript: str | None = None,
                 media_id: str | None = None,
                 created_at: datetime | None = None,
                 user_id: str | None = None) -> None:
        if media_type not in ("photo", "audio"):
            raise ValueError("media_type must be 'photo' or 'audio'.")
        self.id: str = str(media_id) if media_id is not None else str(uuid.uuid4())
        self.user_id: str | None = str(user_id) if user_id is not None else None
        self.__drive_file_id = drive_file_id  # private, read-only
        self.file_name = file_name
        self.mime_type = mime_type
        self.media_type = media_type
        self.file_size = file_size
        self.entry_id = str(entry_id) if entry_id is not None else None
        self.caption = caption
        self.transcript = transcript
        self.created_at: datetime = created_at or _utcnow()

    @property
    def drive_file_id(self) -> str:
        """Read-only: the Drive id is set once at upload and never edited."""
        return self.__drive_file_id

    def to_dict(self) -> dict:
        return {
            "id": str(self.id), "drive_file_id": self.__drive_file_id,
            "file_name": self.file_name, "mime_type": self.mime_type,
            "media_type": self.media_type, "file_size": self.file_size,
            "entry_id": str(self.entry_id) if self.entry_id is not None else None,
            "caption": self.caption,
            "transcript": self.transcript,
            "user_id": str(self.user_id) if self.user_id is not None else None,
            "created_at": self.created_at.isoformat(),
        }


# -- My Universe (storage pool) -------------------------------------------
# A StorageAccount is one connected cloud account (one Google Drive or
# one OneDrive) inside a pool. A pool is either the shared admin pool
# (pool_id "admin" — every admin email sees the same pool) or one
# regular user's own pool (pool_id = that user's id). The refresh
# token is stored encrypted in the DB and is NEVER in to_dict().
VALID_PROVIDERS = {"google_drive", "onedrive"}
VALID_UNIVERSE_KINDS = {"photo", "video", "file"}


class StorageAccount:
    """One connected Drive/OneDrive account inside a pool."""

    def __init__(self, pool_id: str, provider: str, account_email: str,
                 refresh_token_enc: str = "",
                 quota_total: int = 0, quota_used: int = 0,
                 status: str = "connected", label: str | None = None,
                 account_id: str | None = None,
                 created_at: datetime | None = None) -> None:
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Unknown provider: {provider!r}.")
        if status not in ("connected", "disconnected", "error"):
            raise ValueError(f"Unknown status: {status!r}.")
        self.id: str = str(account_id) if account_id is not None else str(uuid.uuid4())
        self.pool_id = pool_id
        self.provider = provider
        self.account_email = (account_email or "").strip().lower()
        self.label = label or self.account_email
        self.__refresh_token_enc = refresh_token_enc  # private: never in to_dict()
        self.quota_total = int(quota_total or 0)
        self.quota_used = int(quota_used or 0)
        self.status = status
        self.created_at: datetime = created_at or _utcnow()

    @property
    def refresh_token_enc(self) -> str:
        return self.__refresh_token_enc

    @property
    def free_bytes(self) -> int:
        """Free bytes, or -1 when the quota is unknown (total 0)."""
        if self.quota_total <= 0:
            return -1
        return max(0, self.quota_total - self.quota_used)

    def to_dict(self) -> dict:
        # No token here — responses must never carry credentials.
        return {
            "id": str(self.id), "pool_id": self.pool_id,
            "provider": self.provider, "account_email": self.account_email,
            "label": self.label,
            "quota_total": self.quota_total, "quota_used": self.quota_used,
            "free_bytes": self.free_bytes,
            "status": self.status,
            "created_at": self.created_at.isoformat(),
        }


class UniverseFile:
    """One file in My Universe. The bytes live in a provider account;
    only the remote id + metadata live here. Original bytes are never
    re-encoded: upload stores them as-is and download streams them back.
    """

    def __init__(self, pool_id: str, provider: str, remote_file_id: str,
                 file_name: str, mime_type: str, kind: str,
                 file_size: int = 0, storage_account_id: str | None = None,
                 file_id: str | None = None,
                 created_at: datetime | None = None) -> None:
        if provider not in VALID_PROVIDERS:
            raise ValueError(f"Unknown provider: {provider!r}.")
        if kind not in VALID_UNIVERSE_KINDS:
            raise ValueError(f"Unknown kind: {kind!r}.")
        self.id: str = str(file_id) if file_id is not None else str(uuid.uuid4())
        self.pool_id = pool_id
        self.storage_account_id = (
            str(storage_account_id) if storage_account_id is not None else None)
        self.provider = provider
        self.__remote_file_id = remote_file_id  # private, read-only
        self.file_name = file_name
        self.mime_type = mime_type
        self.kind = kind
        self.file_size = int(file_size or 0)
        self.created_at: datetime = created_at or _utcnow()

    @property
    def remote_file_id(self) -> str:
        return self.__remote_file_id

    def to_dict(self) -> dict:
        return {
            "id": str(self.id), "pool_id": self.pool_id,
            "storage_account_id": self.storage_account_id,
            "provider": self.provider,
            "remote_file_id": self.__remote_file_id,
            "file_name": self.file_name, "mime_type": self.mime_type,
            "kind": self.kind, "file_size": self.file_size,
            "created_at": self.created_at.isoformat(),
        }
