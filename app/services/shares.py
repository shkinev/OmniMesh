from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.config import get_settings
from app.db import get_db, utc_now
from app.events import event_bus
from app.models import ShareOut
from app.security import (
    decrypt_token,
    encrypt_token,
    generate_id,
    generate_share_api_key,
    generate_share_token,
    hash_token,
    validate_safe_name,
)
from app.services.threads import get_thread_row

SHARE_ALLOWED_EXTENSIONS: dict[str, str] = {
    ".html": "html",
    ".htm": "html",
    ".md": "md",
}

NOINDEX_META_TAG = '<meta name="robots" content="noindex, nofollow, noarchive, nosnippet, noimageindex">'
HEAD_OPEN_RE = re.compile(r"(<head\b[^>]*>)", re.IGNORECASE)


def _compute_share_status(row: Any, now_iso: str) -> str:
    if row["revoked_at"] is not None:
        return "revoked"
    if row["expires_at"] <= now_iso:
        return "expired"
    if row["max_views"] is not None and int(row["views_count"]) >= int(row["max_views"]):
        return "exhausted"
    return "active"


def _row_to_share_out(
    row: Any,
    now_iso: str,
    base_url: str | None = None,
    raw_token: str | None = None,
    include_url: bool = False,
) -> ShareOut:
    url: str | None = None
    if include_url:
        tok = raw_token or decrypt_token(row["token_enc"])
        if tok and not tok.startswith("<unavailable"):
            burl = (base_url or get_settings().clean_base_url).rstrip("/")
            url = f"{burl}/s/{tok}"
    max_v = row["max_views"]
    return ShareOut(
        id=row["id"],
        url=url,
        thread_id=row["thread_id"],
        title=row["title"],
        filename=row["filename"],
        format=row["format"],
        size_bytes=int(row["size_bytes"]),
        sha256=row["sha256"],
        one_time=(max_v == 1),
        max_views=max_v,
        views_count=int(row["views_count"]),
        status=_compute_share_status(row, now_iso),
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        created_by_type=row["created_by_type"],
        created_by_label=row["created_by_label"],
        last_viewed_at=row["last_viewed_at"],
        created_at=row["created_at"],
    )


def inject_noindex_meta(html_text: str) -> str:
    """Inject a noindex robots meta tag into an HTML document."""
    if HEAD_OPEN_RE.search(html_text):
        return HEAD_OPEN_RE.sub(rf"\1\n{NOINDEX_META_TAG}", html_text, count=1)
    return f"{NOINDEX_META_TAG}\n{html_text}"


def _delete_share_file(storage_path: str) -> None:
    settings = get_settings()
    base_dir = settings.shares_dir.resolve()
    abs_path = (settings.shares_dir / storage_path).resolve()
    if str(abs_path).startswith(str(base_dir)) and abs_path.is_file():
        try:
            abs_path.unlink()
        except OSError:
            pass


def create_share(
    filename: str,
    raw_bytes: bytes,
    created_by_type: str,
    created_by_label: str,
    title: str | None = None,
    one_time: bool = False,
    max_views: int | None = None,
    ttl_minutes: int = 1440,
    thread_id: str | None = None,
    created_by_key_id: str | None = None,
    base_url: str | None = None,
) -> ShareOut:
    settings = get_settings()
    safe_name = validate_safe_name(filename, require_allowed_ext=False)
    dot_idx = safe_name.rfind(".")
    ext = safe_name[dot_idx:].lower() if dot_idx != -1 else ""
    fmt = SHARE_ALLOWED_EXTENSIONS.get(ext)
    if not fmt:
        raise HTTPException(
            status_code=400,
            detail="Для публикаций поддерживаются только файлы .html, .htm и .md.",
        )

    if len(raw_bytes) == 0:
        raise HTTPException(status_code=400, detail="Содержимое файла не может быть пустым.")
    if len(raw_bytes) > settings.max_file_size_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Файл превышает максимальный размер {settings.max_file_size_mb} МБ.",
        )

    # Validate UTF-8 text
    try:
        raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="HTML/Markdown файл должен быть в кодировке UTF-8.")

    if ttl_minutes < 1 or ttl_minutes > 129_600:
        raise HTTPException(status_code=400, detail="Срок жизни должен быть от 1 минуты до 90 дней (129600 мин).")

    eff_max_views = 1 if one_time else max_views
    if eff_max_views is not None and (eff_max_views < 1 or eff_max_views > 100_000):
        raise HTTPException(status_code=400, detail="max_views должен быть в диапазоне 1..100000.")

    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now_dt.isoformat().replace("+00:00", "Z")
    expires_iso = (now_dt + timedelta(minutes=ttl_minutes)).isoformat().replace("+00:00", "Z")

    share_id = generate_id("shr")
    token = generate_share_token()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    rel_path = f"{share_id}_{safe_name}"
    abs_path = (settings.shares_dir / rel_path).resolve()
    base_dir = settings.shares_dir.resolve()
    if not str(abs_path).startswith(str(base_dir)):
        raise HTTPException(status_code=400, detail="Некорректный путь хранения.")

    clean_title = (title or "").strip() or safe_name

    with get_db(write=True) as conn:
        if thread_id is not None:
            t_row = get_thread_row(conn, thread_id)
            if t_row["status"] == "closed":
                raise HTTPException(status_code=409, detail="Тред закрыт (read-only).")

        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_bytes(raw_bytes)

        conn.execute(
            """
            INSERT INTO shares (
                id, token_hash, token_enc, thread_id, title, filename, format,
                storage_path, size_bytes, sha256, max_views, views_count,
                expires_at, revoked_at, created_by_type, created_by_label,
                created_by_key_id, last_viewed_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL, ?, ?, ?, NULL, ?)
            """,
            (
                share_id,
                hash_token(token),
                encrypt_token(token),
                thread_id,
                clean_title,
                safe_name,
                fmt,
                rel_path,
                len(raw_bytes),
                digest,
                eff_max_views,
                expires_iso,
                created_by_type,
                created_by_label,
                created_by_key_id,
                now_iso,
            ),
        )
        row = conn.execute("SELECT * FROM shares WHERE id = ?", (share_id,)).fetchone()

    if thread_id is not None:
        event_bus.notify(
            thread_id,
            event_type="share_created",
            payload={"share_id": share_id, "title": clean_title},
            wake_waiters=False,
        )

    return _row_to_share_out(row, now_iso=now_iso, base_url=base_url, raw_token=token, include_url=True)


def list_shares(
    thread_id: str | None = None,
    created_by_key_id: str | None = None,
    include_urls: bool = False,
    base_url: str | None = None,
    limit: int = 100,
) -> list[ShareOut]:
    now_iso = utc_now()
    with get_db() as conn:
        if thread_id is not None:
            rows = conn.execute(
                "SELECT * FROM shares WHERE thread_id = ? ORDER BY created_at DESC LIMIT ?",
                (thread_id, limit),
            ).fetchall()
        elif created_by_key_id is not None:
            rows = conn.execute(
                "SELECT * FROM shares WHERE created_by_key_id = ? ORDER BY created_at DESC LIMIT ?",
                (created_by_key_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM shares ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [_row_to_share_out(r, now_iso=now_iso, base_url=base_url, include_url=include_urls) for r in rows]


def inspect_share_by_token(token: str) -> tuple[str, dict[str, Any] | None]:
    """Check share metadata without consuming a view."""
    if not token:
        return ("not_found", None)
    now_iso = utc_now()
    th = hash_token(token)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM shares WHERE token_hash = ?", (th,)).fetchone()
    if not row:
        return ("not_found", None)
    status = _compute_share_status(row, now_iso)
    return (status, dict(row))


def consume_and_read_share(token: str) -> tuple[str, dict[str, Any] | None, str]:
    """Atomically increment views_count and return (status, metadata, content_text).

    Safe against concurrent requests on one-time links (uses BEGIN IMMEDIATE + WHERE guard).
    """
    if not token:
        return ("not_found", None, "")
    now_iso = utc_now()
    th = hash_token(token)
    settings = get_settings()
    base_dir = settings.shares_dir.resolve()

    storage_to_delete: str | None = None
    with get_db(write=True) as conn:
        row = conn.execute("SELECT * FROM shares WHERE token_hash = ?", (th,)).fetchone()
        if not row:
            return ("not_found", None, "")

        status = _compute_share_status(row, now_iso)
        if status != "active":
            return (status, dict(row), "")

        cur = conn.execute(
            """
            UPDATE shares
            SET views_count = views_count + 1, last_viewed_at = ?
            WHERE id = ?
              AND revoked_at IS NULL
              AND expires_at > ?
              AND (max_views IS NULL OR views_count < max_views)
            """,
            (now_iso, row["id"], now_iso),
        )
        if cur.rowcount != 1:
            return ("exhausted", dict(row), "")

        updated = conn.execute("SELECT * FROM shares WHERE id = ?", (row["id"],)).fetchone()
        abs_path = (settings.shares_dir / updated["storage_path"]).resolve()
        if not str(abs_path).startswith(str(base_dir)) or not abs_path.is_file():
            return ("expired", dict(updated), "")

        content_text = abs_path.read_text(encoding="utf-8")
        if updated["max_views"] is not None and int(updated["views_count"]) >= int(updated["max_views"]):
            storage_to_delete = updated["storage_path"]
        meta = dict(updated)

    if storage_to_delete:
        _delete_share_file(storage_to_delete)

    return ("ok", meta, content_text)


def revoke_share(share_id: str, owner_key_id: str | None = None) -> None:
    now_iso = utc_now()
    storage_path: str | None = None
    with get_db(write=True) as conn:
        row = conn.execute(
            "SELECT id, storage_path, created_by_key_id FROM shares WHERE id = ?",
            (share_id,),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Публикация не найдена.")
        if owner_key_id is not None and row["created_by_key_id"] != owner_key_id:
            raise HTTPException(status_code=403, detail="Нельзя отозвать публикацию, созданную другим ключом.")
        storage_path = row["storage_path"]
        conn.execute("UPDATE shares SET revoked_at = ? WHERE id = ?", (now_iso, share_id))
    if storage_path:
        _delete_share_file(storage_path)


def purge_expired_shares() -> int:
    """Remove on-disk payloads for expired, revoked, or exhausted shares."""
    now_iso = utc_now()
    cleaned = 0
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, storage_path FROM shares
            WHERE revoked_at IS NOT NULL
               OR expires_at <= ?
               OR (max_views IS NOT NULL AND views_count >= max_views)
            """,
            (now_iso,),
        ).fetchall()
    settings = get_settings()
    base_dir = settings.shares_dir.resolve()
    for r in rows:
        abs_path = (settings.shares_dir / r["storage_path"]).resolve()
        if str(abs_path).startswith(str(base_dir)) and abs_path.is_file():
            try:
                abs_path.unlink()
                cleaned += 1
            except OSError:
                pass
    return cleaned


# ---------------------------------------------------------------------------
# Standalone Publisher API Keys (om_pub_...)
# ---------------------------------------------------------------------------

def create_share_api_key(name: str) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Название ключа не может быть пустым.")
    kid = generate_id("spk")
    raw_key = generate_share_api_key()
    prefix = raw_key[:14] + "…"
    now_iso = utc_now()
    with get_db(write=True) as conn:
        conn.execute(
            """
            INSERT INTO share_api_keys (id, name, key_hash, key_prefix, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (kid, clean_name[:100], hash_token(raw_key), prefix, now_iso),
        )
    return {
        "id": kid,
        "name": clean_name[:100],
        "api_key": raw_key,
        "key_prefix": prefix,
        "created_at": now_iso,
    }


def list_share_api_keys() -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, name, key_prefix, last_used_at, revoked_at, created_at FROM share_api_keys ORDER BY created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def revoke_share_api_key(key_id: str) -> None:
    now_iso = utc_now()
    with get_db(write=True) as conn:
        cur = conn.execute(
            "UPDATE share_api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now_iso, key_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="API-ключ не найден или уже отозван.")


def resolve_share_api_key(token: str) -> dict[str, Any] | None:
    if not token or not token.startswith("om_pub_"):
        return None
    kh = hash_token(token)
    now_iso = utc_now()
    with get_db(write=True) as conn:
        row = conn.execute(
            "SELECT id, name FROM share_api_keys WHERE key_hash = ? AND revoked_at IS NULL",
            (kh,),
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE share_api_keys SET last_used_at = ? WHERE id = ?", (now_iso, row["id"]))
        return dict(row)
