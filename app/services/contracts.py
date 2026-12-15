from __future__ import annotations

import difflib
import hashlib
from typing import Any

from fastapi import HTTPException

from app.config import get_settings
from app.db import get_db, utc_now
from app.events import event_bus
from app.models import ContractPutRequest
from app.security import generate_id, validate_safe_name
from app.services.threads import _insert_system_message_in_tx, get_thread_row


def list_contracts(thread_id: str) -> list[dict[str, Any]]:
    with get_db() as conn:
        get_thread_row(conn, thread_id)
        rows = conn.execute(
            """
            SELECT id, name, current_version, updated_at
            FROM contracts
            WHERE thread_id = ?
            ORDER BY name ASC
            """,
            (thread_id,),
        ).fetchall()
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "version": r["current_version"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def get_contract(thread_id: str, name: str, version: int | None = None) -> dict[str, Any]:
    safe_name = validate_safe_name(name)
    with get_db() as conn:
        get_thread_row(conn, thread_id)
        c = conn.execute(
            "SELECT * FROM contracts WHERE thread_id = ? AND name = ?",
            (thread_id, safe_name),
        ).fetchone()
        if not c:
            raise HTTPException(status_code=404, detail=f"Контракт '{safe_name}' не найден.")

        target_ver = version if version is not None else int(c["current_version"])
        ver_row = conn.execute(
            """
            SELECT * FROM contract_versions
            WHERE contract_id = ? AND version = ?
            """,
            (c["id"], target_ver),
        ).fetchone()
        if not ver_row:
            raise HTTPException(
                status_code=404,
                detail=f"Версия v{target_ver} контракта '{safe_name}' не найдена.",
            )

        all_versions = conn.execute(
            """
            SELECT version, change_summary, author_type, author_label, sha256, created_at
            FROM contract_versions
            WHERE contract_id = ?
            ORDER BY version DESC
            """,
            (c["id"],),
        ).fetchall()

    return {
        "name": c["name"],
        "version": ver_row["version"],
        "current_version": c["current_version"],
        "content_md": ver_row["content_md"],
        "sha256": ver_row["sha256"],
        "change_summary": ver_row["change_summary"],
        "author_type": ver_row["author_type"],
        "author_label": ver_row["author_label"],
        "created_at": ver_row["created_at"],
        "updated_at": c["updated_at"],
        "versions": [dict(v) for v in all_versions],
    }


def get_contract_diff(
    thread_id: str,
    name: str,
    from_version: int,
    to_version: int,
) -> dict[str, Any]:
    safe_name = validate_safe_name(name)
    with get_db() as conn:
        get_thread_row(conn, thread_id)
        c = conn.execute(
            "SELECT * FROM contracts WHERE thread_id = ? AND name = ?",
            (thread_id, safe_name),
        ).fetchone()
        if not c:
            raise HTTPException(status_code=404, detail=f"Контракт '{safe_name}' не найден.")

        v1 = conn.execute(
            "SELECT * FROM contract_versions WHERE contract_id = ? AND version = ?",
            (c["id"], from_version),
        ).fetchone()
        v2 = conn.execute(
            "SELECT * FROM contract_versions WHERE contract_id = ? AND version = ?",
            (c["id"], to_version),
        ).fetchone()
        if not v1 or not v2:
            raise HTTPException(status_code=404, detail="Указанная версия контракта не найдена.")

    old_lines = v1["content_md"].splitlines()
    new_lines = v2["content_md"].splitlines()
    unified = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"{safe_name} (v{from_version})",
            tofile=f"{safe_name} (v{to_version})",
            lineterm="",
        )
    )
    diff_rows: list[dict[str, str]] = []
    for line in unified:
        if line.startswith("+++") or line.startswith("---"):
            kind = "meta"
        elif line.startswith("@@"):
            kind = "hunk"
        elif line.startswith("+"):
            kind = "add"
        elif line.startswith("-"):
            kind = "del"
        else:
            kind = "ctx"
        diff_rows.append({"kind": kind, "text": line})

    return {
        "name": safe_name,
        "from_version": from_version,
        "to_version": to_version,
        "unified_text": "\n".join(unified),
        "rows": diff_rows,
    }


def put_contract(
    thread_id: str,
    name: str,
    req: ContractPutRequest,
    author_type: str,
    author_label: str,
    participant_id: str | None = None,
) -> dict[str, Any]:
    safe_name = validate_safe_name(name)
    settings = get_settings()
    if len(req.content_md) > settings.max_message_chars * 2:
        raise HTTPException(status_code=413, detail="Размер контракта превышает допустимый лимит.")

    now = utc_now()
    digest = hashlib.sha256(req.content_md.encode("utf-8")).hexdigest()

    with get_db(write=True) as conn:
        thread = get_thread_row(conn, thread_id)
        if author_type == "agent" and thread["status"] != "active":
            raise HTTPException(
                status_code=409,
                detail=f"Нельзя обновить контракт: тред в статусе '{thread['status']}'.",
            )
        if thread["status"] == "closed":
            raise HTTPException(status_code=409, detail="Тред закрыт (read-only).")

        existing = conn.execute(
            "SELECT * FROM contracts WHERE thread_id = ? AND name = ?",
            (thread_id, safe_name),
        ).fetchone()

        if existing is None:
            if req.expected_version != 0:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": f"Контракт '{safe_name}' ещё не существует (текущая версия 0, передано expected_version={req.expected_version}).",
                        "current_version": 0,
                        "content_md": "",
                    },
                )
            contract_id = generate_id("cnt")
            new_version = 1
            conn.execute(
                """
                INSERT INTO contracts (id, thread_id, name, current_version, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (contract_id, thread_id, safe_name, new_version, now),
            )
        else:
            current_ver = int(existing["current_version"])
            if req.expected_version != current_ver:
                latest_row = conn.execute(
                    "SELECT content_md FROM contract_versions WHERE contract_id = ? AND version = ?",
                    (existing["id"], current_ver),
                ).fetchone()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": f"Конфликт версий контракта '{safe_name}': ожидалась v{req.expected_version}, актуальна v{current_ver}.",
                        "current_version": current_ver,
                        "content_md": latest_row["content_md"] if latest_row else "",
                        "updated_at": existing["updated_at"],
                    },
                )
            contract_id = existing["id"]
            new_version = current_ver + 1
            conn.execute(
                "UPDATE contracts SET current_version = ?, updated_at = ? WHERE id = ?",
                (new_version, now, contract_id),
            )

        ver_id = generate_id("cvr")
        conn.execute(
            """
            INSERT INTO contract_versions (
                id, contract_id, version, content_md, sha256,
                change_summary, author_type, author_label, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ver_id,
                contract_id,
                new_version,
                req.content_md,
                digest,
                req.change_summary.strip(),
                author_type,
                author_label,
                now,
            ),
        )

        # Anti-stale-agreement: reset any confirmed agreements upon contract modification
        reset_cur = conn.execute(
            """
            UPDATE participants
            SET agreed_at = NULL, agreed_seq = NULL
            WHERE thread_id = ? AND agreed_at IS NOT NULL
            """,
            (thread_id,),
        )
        if reset_cur.rowcount > 0:
            _insert_system_message_in_tx(
                conn,
                thread_id,
                f"Согласие сброшено из-за обновления контракта `{safe_name}` до `v{new_version}` ({author_label}).",
                now,
            )

        conn.execute(
            "UPDATE threads SET updated_at = ?, last_activity_at = ? WHERE id = ?",
            (now, now, thread_id),
        )
        if participant_id:
            conn.execute(
                "UPDATE participants SET last_seen_at = ? WHERE id = ?",
                (now, participant_id),
            )

    event_bus.notify(
        thread_id,
        event_type="contract_updated",
        payload={"name": safe_name, "version": new_version},
    )
    return {
        "name": safe_name,
        "version": new_version,
        "sha256": digest,
        "change_summary": req.change_summary.strip(),
        "updated_at": now,
    }
