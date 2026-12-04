"""My Universe — the storage pool.

One pool, many cloud accounts. The rules, in one place:

- Pool identity: every admin email (``ADMIN_EMAIL`` + ``ADMIN_EMAILS``)
  shares ONE pool, ``pool_id = "admin"`` — so any of the admin emails
  logging in sees the whole pool (all 5 Google Drives + all 5
  OneDrives, ~100 GB), never just that one email's 20 GB. A regular
  user gets their own pool (``pool_id = their user id``) and can only
  ever see their own accounts and files; their rows are scoped by
  ``pool_id`` in every query, so admin data can never leak to them.
- One file, one account: a file is never split across accounts. An
  upload goes to the connected account with the most free space that
  the file fits in. If no account has room, the upload is refused
  with a friendly message instead of half-uploading.
- Original quality: bytes are stored exactly as uploaded and streamed
  back exactly as stored. Nothing here re-encodes, resizes or
  compresses — no thumbnails are generated from the original either.
- Disconnect is not delete: disconnecting an account only hides its
  files (they are filtered out of listings and pool totals) until it
  is reconnected, when the same rows become visible again.
"""
from __future__ import annotations

import hashlib
import hmac as hmac_mod
import logging

from ..core.config import settings

logger = logging.getLogger("mydimension.universe")

ADMIN_POOL_ID = "admin"

# OneDrive simple upload (PUT ...:/content) caps at 250 MB, so the
# whole pool uses the same limit — an upload that fits nowhere is
# refused up front instead of failing halfway on one provider.
MAX_UNIVERSE_FILE_SIZE = 250 * 1024 * 1024  # 250 MB

UNIVERSE_ROOT_FOLDER = "My Universe"
UNIVERSE_SUBFOLDERS = {"photo": "Photos", "video": "Videos", "file": "Files"}


def is_admin_email(email: str | None) -> bool:
    """True when *email* is in the admin allowlist (config)."""
    if not email:
        return False
    return email.strip().lower() in settings.admin_emails


def pool_id_for_user(user: dict) -> str:
    """The pool a signed-in user sees: shared "admin", or their own id."""
    if is_admin_email(user.get("email")):
        return ADMIN_POOL_ID
    return str(user["id"])


def classify_kind(mime_type: str) -> str:
    """File kind from its MIME type: photo / video / everything else.

    Audio (mp3 etc.) is kind "file": the user asked for mp3s to live in
    the Files tab, not in Photos.
    """
    mime = (mime_type or "").split(";")[0].strip().lower()
    if mime.startswith("image/"):
        return "photo"
    if mime.startswith("video/"):
        return "video"
    return "file"


def choose_account(accounts: list[dict], file_size: int) -> dict | None:
    """Pick where an upload goes: the connected account with the most
    free space that the file fits in. Returns ``None`` when no account
    can take it. Accounts with unknown quota (total 0) are only used
    when no account can prove it has room — the provider then enforces
    its own limit on upload.
    """
    connected = [a for a in accounts if a.get("status") == "connected"]
    if not connected:
        return None
    with_room = []
    for account in connected:
        total = int(account.get("quota_total") or 0)
        used = int(account.get("quota_used") or 0)
        if total > 0 and total - used >= file_size:
            with_room.append((total - used, account))
    if with_room:
        with_room.sort(key=lambda item: -item[0])
        return with_room[0][1]
    known = [a for a in connected if int(a.get("quota_total") or 0) > 0]
    if known:
        return None  # every known quota is too small; do not guess
    return connected[0]  # no quota known anywhere: try the first account


def pool_totals(accounts: list[dict]) -> dict:
    """Summed quota over CONNECTED accounts only — a disconnected
    account's storage is not usable, so it is not counted."""
    connected = [a for a in accounts if a.get("status") == "connected"]
    total = sum(int(a.get("quota_total") or 0) for a in connected)
    used = sum(int(a.get("quota_used") or 0) for a in connected)
    return {
        "quota_total": total,
        "quota_used": used,
        "quota_free": max(0, total - used),
        "connected_accounts": len(connected),
        "total_accounts": len(accounts),
    }


def format_gb(num_bytes: int) -> str:
    """Bytes -> '12.5 GB' for the pool bar (one decimal, GB units)."""
    return f"{num_bytes / (1024 ** 3):.1f} GB"


# -- pool OAuth state ------------------------------------------------------
# The Google consent flow reuses the single registered redirect
# (/auth/drive/callback), so the universe connect state is a signed
# "universe:<pool_id>:<provider>:<sig>" string the callback can tell
# apart from a normal per-user Drive state. The same signed state is
# used for the OneDrive callback.

def make_pool_state(pool_id: str, provider: str) -> str:
    payload = f"universe|{pool_id}|{provider}"
    sig = hmac_mod.new(settings.session_secret.encode(), payload.encode(),
                       hashlib.sha256).hexdigest()
    return f"universe:{pool_id}:{provider}:{sig}"


def verify_pool_state(state: str) -> tuple[str, str] | None:
    """Return (pool_id, provider) if *state* is a valid pool state."""
    if not state or not state.startswith("universe:"):
        return None
    parts = state.split(":")
    if len(parts) != 4:
        return None
    _, pool_id, provider, sig = parts
    if provider not in ("google_drive", "onedrive"):
        return None
    payload = f"universe|{pool_id}|{provider}"
    expected = hmac_mod.new(settings.session_secret.encode(), payload.encode(),
                            hashlib.sha256).hexdigest()
    if not hmac_mod.compare_digest(sig, expected):
        return None
    return pool_id, provider
