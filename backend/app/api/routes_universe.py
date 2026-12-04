"""My Universe — the storage pool routes.

- GET  /api/universe/pool — this user's pool: quota totals + accounts
  (never any token). Admin emails see the shared admin pool (~100 GB);
  anyone else sees only their own pool.
- GET  /api/universe/accounts — same account list.
- GET  /api/universe/drive/connect?provider=google_drive|onedrive —
  start the provider consent flow for this pool. Google reuses the
  registered /auth/drive/callback; OneDrive uses
  /api/universe/onedrive/callback (register it in the Azure app).
- GET  /api/universe/onedrive/callback — Microsoft returns here.
- POST /api/universe/accounts/{id}/disconnect — hide the account's
  files (token cleared, row + files kept; reconnect restores them).
- POST /api/universe/accounts/{id}/refresh — re-read quota from the
  provider (best-effort; a failed read leaves stored values).
- GET  /api/universe/files?kind=photo|video|file — unified file list
  (disconnected accounts' files are hidden, never deleted).
- POST /api/universe/upload — multipart file; routed to the connected
  account with the most free space it fits in. Original bytes only:
  no re-encoding, resizing or compression, ever.
- GET  /api/universe/files/{id}/download — the original bytes back.
- DELETE /api/universe/files/{id} — delete remotely + the row.

Every route is scoped by pool_id, so one user's files can never
appear in another user's list — the pool check happens before any
row is read.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import RedirectResponse

from ..core.config import settings
from ..core.security import require_user
from ..services.database_manager import db_manager
from ..services.drive_auth import (
    DriveAuthError,
    build_drive_auth_url,
    decrypt_refresh_token,
    encrypt_refresh_token,
    exchange_code_for_tokens,
    get_drive_redirect_uri,
    revoke_refresh_token,
)
from ..services.drive_service import (
    DriveNotConfiguredError,
    get_drive_service_for_account,
)
from ..services.onedrive_service import (
    OneDriveError,
    OneDriveNotConfiguredError,
    build_onedrive_auth_url,
    exchange_code_for_tokens as ms_exchange_code,
    get_account_email as ms_get_account_email,
    get_onedrive_service_for_account,
)
from ..services.universe import (
    MAX_UNIVERSE_FILE_SIZE,
    UNIVERSE_SUBFOLDERS,
    choose_account,
    classify_kind,
    format_gb,
    is_admin_email,
    make_pool_state,
    pool_id_for_user,
    pool_totals,
    verify_pool_state,
)

logger = logging.getLogger("mydimension.universe_routes")

router = APIRouter(prefix="/api/universe", tags=["universe"])


def _pool(user: dict) -> str:
    return pool_id_for_user(user)


def _accounts(pool_id: str) -> list[dict]:
    return db_manager.list_storage_accounts(pool_id)


def _connected_ids(pool_id: str) -> set[str]:
    return {str(a["id"]) for a in _accounts(pool_id)
            if a.get("status") == "connected"}


def _universe_url(result: str) -> str:
    return f"{settings.frontend_origin.rstrip('/')}/?universe={result}#/universe"


@router.get("/pool")
def get_pool(_user: dict = Depends(require_user)):
    pool_id = _pool(_user)
    accounts = _accounts(pool_id)
    totals = pool_totals(accounts)
    return {
        "pool_id": pool_id,
        "is_admin_pool": pool_id == "admin",
        "is_admin": is_admin_email(_user.get("email")),
        "quota_total": totals["quota_total"],
        "quota_used": totals["quota_used"],
        "quota_free": totals["quota_free"],
        "quota_total_gb": format_gb(totals["quota_total"]),
        "quota_used_gb": format_gb(totals["quota_used"]),
        "connected_accounts": totals["connected_accounts"],
        "total_accounts": totals["total_accounts"],
        "accounts": accounts,
    }


@router.get("/accounts")
def list_accounts(_user: dict = Depends(require_user)):
    return _accounts(_pool(_user))


@router.get("/drive/connect")
def universe_connect(provider: str = "google_drive",
                     _user: dict = Depends(require_user)):
    """Start the provider consent flow for this user's pool."""
    pool_id = _pool(_user)
    state = make_pool_state(pool_id, provider)
    if provider == "google_drive":
        if not settings.google_client_id:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                detail="Google sign-in is not configured yet.")
        try:
            # include_email: the pool must learn which Google account
            # connected; drive.file alone cannot read the userinfo.
            url = build_drive_auth_url(state, include_email=True)
        except DriveAuthError as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                detail=str(exc)) from exc
        return RedirectResponse(url, status_code=303)
    if provider == "onedrive":
        if not settings.onedrive_configured:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="OneDrive is not set up yet. The Microsoft app "
                       "(MS_CLIENT_ID / MS_CLIENT_SECRET) needs to be added "
                       "in the server settings first.")
        return RedirectResponse(build_onedrive_auth_url(state), status_code=303)
    raise HTTPException(status_code=400,
                        detail="provider must be 'google_drive' or 'onedrive'.")


@router.get("/onedrive/callback", include_in_schema=False)
def onedrive_callback(request: Request, code: str | None = None,
                      state: str | None = None,
                      error: str | None = None):
    """Microsoft returns here after OneDrive consent."""
    from ..core.security import verify_session_token

    if error:
        logger.warning("OneDrive connect cancelled/failed at Microsoft: %s", error)
        return RedirectResponse(_universe_url("error"), status_code=303)
    parsed = verify_pool_state(state or "")
    if not parsed or not code:
        return RedirectResponse(_universe_url("error"), status_code=303)
    pool_id, _provider = parsed
    session = request.cookies.get("mydimension_session")
    email = verify_session_token(session) if session else None
    user = db_manager.get_user_by_email(email) if email else None
    if user is None:
        return RedirectResponse(_universe_url("error"), status_code=303)
    allowed = (pool_id == "admin" and is_admin_email(user["email"])) or (
        pool_id == str(user["id"]))
    if not allowed:
        logger.warning("Universe OneDrive callback: user is not in pool %s.", pool_id)
        return RedirectResponse(_universe_url("error"), status_code=303)
    try:
        tokens = ms_exchange_code(code)
        account_email = ms_get_account_email(tokens["access_token"])
        encrypted = encrypt_refresh_token(tokens["refresh_token"])
        quota_total, quota_used = 0, 0
        try:
            service = get_onedrive_service_for_account(encrypted)
            quota_total, quota_used = service.quota()
        except Exception as exc:  # quota read must not fail the connect
            logger.warning("Universe OneDrive quota read failed: %s", exc)
        db_manager.upsert_storage_account(
            pool_id, "onedrive", account_email, encrypted,
            quota_total=quota_total, quota_used=quota_used)
    except (OneDriveError, OneDriveNotConfiguredError) as exc:
        logger.warning("Universe OneDrive connect failed: %s", exc)
        return RedirectResponse(_universe_url("error"), status_code=303)
    except Exception as exc:  # never leak a traceback to the browser
        logger.exception("Universe OneDrive connect failed unexpectedly: %s", exc)
        return RedirectResponse(_universe_url("error"), status_code=303)
    return RedirectResponse(_universe_url("connected"), status_code=303)


@router.post("/accounts/{account_id}/disconnect")
def disconnect_account(account_id: str, _user: dict = Depends(require_user)):
    pool_id = _pool(_user)
    account = db_manager.get_storage_account(account_id, pool_id=pool_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Storage account not found.")
    token = db_manager.get_storage_account_token(account_id, pool_id=pool_id)
    if token:
        # Best-effort revoke at the provider; a failure still disconnects.
        try:
            if account["provider"] == "google_drive":
                revoke_refresh_token(decrypt_refresh_token(token))
        except Exception:
            pass
    db_manager.set_storage_account_status(account_id, "disconnected",
                                          clear_token=True)
    return {"detail": "Storage account disconnected. Its files are hidden "
                      "until you connect it again."}


@router.post("/accounts/{account_id}/refresh")
def refresh_account(account_id: str, _user: dict = Depends(require_user)):
    """Re-read one account's quota from its provider."""
    pool_id = _pool(_user)
    account = db_manager.get_storage_account(account_id, pool_id=pool_id)
    if account is None:
        raise HTTPException(status_code=404, detail="Storage account not found.")
    if account.get("status") != "connected":
        raise HTTPException(status_code=400,
                            detail="That account is disconnected. Connect it again first.")
    token = db_manager.get_storage_account_token(account_id, pool_id=pool_id)
    if not token:
        raise HTTPException(status_code=400,
                            detail="That account has no saved connection. Connect it again.")
    try:
        if account["provider"] == "google_drive":
            total, used = get_drive_service_for_account(token).quota()
        else:
            total, used = get_onedrive_service_for_account(token).quota()
    except (DriveNotConfiguredError, OneDriveError,
            OneDriveNotConfiguredError, DriveAuthError) as exc:
        db_manager.set_storage_account_status(account_id, "error")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=str(exc)) from exc
    updated = db_manager.set_storage_account_status(
        account_id, "connected", quota_total=total, quota_used=used)
    return updated or account


@router.get("/files")
def list_files(kind: str | None = None, _user: dict = Depends(require_user)):
    pool_id = _pool(_user)
    if kind is not None and kind not in ("photo", "video", "file"):
        raise HTTPException(status_code=400,
                            detail="kind must be 'photo', 'video' or 'file'.")
    return db_manager.list_universe_files(
        pool_id, kind=kind, connected_account_ids=_connected_ids(pool_id))


@router.post("/upload", status_code=status.HTTP_201_CREATED)
async def upload_file(file: UploadFile = File(...),
                      _user: dict = Depends(require_user)):
    pool_id = _pool(_user)
    accounts = _accounts(pool_id)
    if not any(a.get("status") == "connected" for a in accounts):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No storage is connected yet. Connect a Google Drive or "
                   "OneDrive account in My Universe first.")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(data) > MAX_UNIVERSE_FILE_SIZE:
        raise HTTPException(status_code=400,
                            detail="File is too large (max 250 MB).")
    mime_type = (file.content_type or "application/octet-stream").split(";")[0].strip().lower()
    kind = classify_kind(mime_type)
    target = choose_account(accounts, len(data))
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_507_INSUFFICIENT_STORAGE,
            detail="No connected storage has enough free space for this file. "
                   "A file is never split across accounts — free space in one "
                   "account, or connect another account.")
    file_name = file.filename or "upload"
    try:
        if target["provider"] == "google_drive":
            token = db_manager.get_storage_account_token(
                str(target["id"]), pool_id=pool_id)
            service = get_drive_service_for_account(token)
            remote_id = service.upload(
                file_name, mime_type, data, kind,
                subfolder=UNIVERSE_SUBFOLDERS[kind])
        else:
            token = db_manager.get_storage_account_token(
                str(target["id"]), pool_id=pool_id)
            service = get_onedrive_service_for_account(token)
            remote_id = service.upload(file_name, mime_type, data, kind)
    except (DriveNotConfiguredError, OneDriveError,
            OneDriveNotConfiguredError, DriveAuthError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=str(exc)) from exc
    record = db_manager.create_universe_file(
        pool_id, target["provider"], remote_id, file_name, mime_type, kind,
        len(data), storage_account_id=str(target["id"]))
    # Keep the stored quota roughly in step with the upload.
    try:
        db_manager.set_storage_account_status(
            str(target["id"]), "connected",
            quota_used=int(target.get("quota_used") or 0) + len(data))
    except Exception:
        pass
    return record


@router.get("/files/{file_id}/download")
def download_file(file_id: str, _user: dict = Depends(require_user)):
    pool_id = _pool(_user)
    record = db_manager.get_universe_file(file_id, pool_id)
    if record is None:
        raise HTTPException(status_code=404, detail="File not found.")
    account_id = record.get("storage_account_id")
    account = (db_manager.get_storage_account(str(account_id), pool_id=pool_id)
               if account_id else None)
    if account is None or account.get("status") != "connected":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The storage account holding this file is disconnected. "
                   "Connect it again to download the file.")
    token = db_manager.get_storage_account_token(str(account["id"]), pool_id=pool_id)
    try:
        if record["provider"] == "google_drive":
            data = get_drive_service_for_account(token).download(
                record["remote_file_id"])
        else:
            data = get_onedrive_service_for_account(token).download(
                record["remote_file_id"])
    except (DriveNotConfiguredError, OneDriveError,
            OneDriveNotConfiguredError, DriveAuthError) as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail=str(exc)) from exc
    # Original bytes back, original filename — never a recompressed copy.
    return Response(content=data, media_type=record["mime_type"],
                    headers={"Content-Disposition":
                             f'attachment; filename="{record["file_name"]}"'})


@router.delete("/files/{file_id}")
def delete_file(file_id: str, _user: dict = Depends(require_user)):
    pool_id = _pool(_user)
    record = db_manager.delete_universe_file(file_id, pool_id)
    if record is None:
        raise HTTPException(status_code=404, detail="File not found.")
    account_id = record.get("storage_account_id")
    if account_id:
        account = db_manager.get_storage_account(str(account_id), pool_id=pool_id)
        token = (db_manager.get_storage_account_token(str(account_id), pool_id=pool_id)
                 if account else None)
        if account and token and account.get("status") == "connected":
            try:
                if record["provider"] == "google_drive":
                    get_drive_service_for_account(token).delete(
                        record["remote_file_id"])
                else:
                    get_onedrive_service_for_account(token).delete(
                        record["remote_file_id"])
            except Exception:
                pass  # record is gone; do not fail the delete on Drive
    return {"detail": "File deleted."}
