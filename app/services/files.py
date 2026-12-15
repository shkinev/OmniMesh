from __future__ import annotations

import base64
import hashlib
import io
import mimetypes
import zipfile
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app.config import get_settings
from app.db import get_db, utc_now
from app.events import event_bus
from app.models import FileSummary
from app.security import generate_id, validate_safe_name
from app.services.threads import get_thread_row


def save_file_bytes(
    thread_id: str,
    filename: str,
    raw_bytes: bytes,
    uploaded_by_type: str,
    uploaded_by_label: str,
    content_type: str | None = None,
    message_id: str | None = None,
) -> FileSummary:
    settings = get_settings()
    safe_name = validate_safe_name(filename, require_allowed_ext=True)

    if len(raw_bytes) > settings.max_file_size_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Файл превышает максимальный размер {settings.max_file_size_mb} МБ.",
        )

    guessed_ct, _ = mimetypes.guess_type(safe_name)
    ct = (content_type or guessed_ct or "application/octet-stream").split(";")[0].strip()
    digest = hashlib.sha256(raw_bytes).hexdigest()
    file_id = generate_id("fil")
    rel_path = f"{thread_id}/{file_id}_{safe_name}"
    abs_path = (settings.files_dir / rel_path).resolve()

    # Double-check storage path stays within files_dir
    base_files_dir = settings.files_dir.resolve()
    if not str(abs_path).startswith(str(base_files_dir)):
        raise HTTPException(status_code=400, detail="Некорректный путь хранения файла.")

    now = utc_now()
    with get_db(write=True) as conn:
        thread = get_thread_row(conn, thread_id)
        if thread["status"] == "closed":
            raise HTTPException(status_code=409, detail="Тред закрыт (read-only).")

        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_bytes(raw_bytes)

        conn.execute(
            """
            INSERT INTO files (
                id, thread_id, message_id, uploaded_by_type, uploaded_by_label,
                filename, content_type, size_bytes, sha256, storage_path, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_id,
                thread_id,
                message_id,
                uploaded_by_type,
                uploaded_by_label,
                safe_name,
                ct,
                len(raw_bytes),
                digest,
                rel_path,
                now,
            ),
        )
        conn.execute(
            "UPDATE threads SET updated_at = ?, last_activity_at = ? WHERE id = ?",
            (now, now, thread_id),
        )

    event_bus.notify(thread_id, event_type="file_uploaded", payload={"file_id": file_id, "filename": safe_name}, wake_waiters=False)

    return FileSummary(
        id=file_id,
        filename=safe_name,
        content_type=ct,
        size_bytes=len(raw_bytes),
        sha256=digest,
        uploaded_by_type=uploaded_by_type,
        uploaded_by_label=uploaded_by_label,
        message_id=message_id,
        created_at=now,
    )


def decode_json_file_payload(content_text: str | None, content_base64: str | None) -> bytes:
    if content_text is not None and content_base64 is not None:
        raise HTTPException(status_code=400, detail="Укажите либо content_text, либо content_base64, но не оба.")
    if content_text is not None:
        return content_text.encode("utf-8")
    if content_base64 is not None:
        try:
            return base64.b64decode(content_base64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="Некорректная строка content_base64.")
    raise HTTPException(status_code=400, detail="Необходимо передать content_text или content_base64.")


def get_file_for_download(thread_id: str, file_id: str) -> tuple[dict[str, Any], Path]:
    settings = get_settings()
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM files WHERE id = ? AND thread_id = ?",
            (file_id, thread_id),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Файл не найден.")

    abs_path = (settings.files_dir / row["storage_path"]).resolve()
    base_dir = settings.files_dir.resolve()
    if not str(abs_path).startswith(str(base_dir)) or not abs_path.is_file():
        raise HTTPException(status_code=404, detail="Файл отсутствует на диске.")

    return dict(row), abs_path


def export_thread_zip(thread_id: str) -> tuple[bytes, str]:
    """Export thread transcript, all contracts (+ versions), and all attachments as ZIP."""
    settings = get_settings()
    with get_db() as conn:
        thread = get_thread_row(conn, thread_id)
        participants = conn.execute(
            "SELECT * FROM participants WHERE thread_id = ? ORDER BY created_at ASC",
            (thread_id,),
        ).fetchall()
        messages = conn.execute(
            """
            SELECT * FROM messages
            WHERE thread_id = ? AND status = 'published'
            ORDER BY seq ASC
            """,
            (thread_id,),
        ).fetchall()
        contracts = conn.execute(
            "SELECT * FROM contracts WHERE thread_id = ? ORDER BY name ASC",
            (thread_id,),
        ).fetchall()
        contract_versions: dict[str, list[Any]] = {}
        for c in contracts:
            contract_versions[c["id"]] = conn.execute(
                "SELECT * FROM contract_versions WHERE contract_id = ? ORDER BY version ASC",
                (c["id"],),
            ).fetchall()
        files = conn.execute(
            "SELECT * FROM files WHERE thread_id = ? ORDER BY created_at ASC",
            (thread_id,),
        ).fetchall()

    # Build thread.md
    lines: list[str] = [
        f"# {thread['title']}",
        "",
        f"- **Thread ID:** `{thread['id']}`",
        f"- **Status:** `{thread['status']}`",
        f"- **Mode:** `{thread['mode']}`",
        f"- **Messages used:** {thread['published_agent_msg_count']} / {thread['max_messages']}",
        f"- **Created at:** {thread['created_at']}",
        f"- **Updated at:** {thread['updated_at']}",
        "",
        "## Участники",
    ]
    for p in participants:
        agreed = f"agreed at {p['agreed_at']}" if p["agreed_at"] else "not agreed"
        lines.append(f"- **{p['display_name']}** (`{p['slug']}`) — {p['role_brief']} [{agreed}]")

    if thread["description_md"]:
        lines.extend(["", "## Стартовый бриф", "", thread["description_md"]])

    lines.extend(["", "## Переписка", ""])
    for m in messages:
        lines.append(f"### #{m['seq']} — {m['author_label']} ({m['author_type']} / {m['intent']}) — {m['published_at'] or m['created_at']}")
        lines.append("")
        lines.append(m["body_md"])
        lines.append("")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("thread.md", "\n".join(lines).encode("utf-8"))

        for c in contracts:
            vers = contract_versions.get(c["id"], [])
            if vers:
                latest = vers[-1]
                zf.writestr(f"contracts/{c['name']}", latest["content_md"].encode("utf-8"))
                for v in vers:
                    zf.writestr(
                        f"contracts/history/{c['name']}.v{v['version']}",
                        v["content_md"].encode("utf-8"),
                    )

        used_names: set[str] = set()
        for f in files:
            fpath = (settings.files_dir / f["storage_path"]).resolve()
            if not fpath.is_file():
                continue
            arc_name = f["filename"]
            if arc_name in used_names:
                arc_name = f"{f['id']}_{arc_name}"
            used_names.add(arc_name)
            zf.writestr(f"files/{arc_name}", fpath.read_bytes())

    zip_filename = f"omnimesh_{thread_id}.zip"
    return buf.getvalue(), zip_filename
