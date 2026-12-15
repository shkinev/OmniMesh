from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from fastapi import HTTPException

from app.config import get_settings
from app.db import get_db, utc_now
from app.events import event_bus
from app.models import FileSummary, MessageCreateRequest, MessageOut
from app.security import generate_id
from app.services.notify import schedule_notification
from app.services.threads import _insert_system_message_in_tx, get_thread_row, update_participant_presence

MENTION_RE = re.compile(r"(?<![a-zA-Z0-9_-])@([a-z0-9][a-z0-9_-]{0,39})\b")


def extract_mentions(body_md: str, valid_slugs: set[str]) -> list[str]:
    found: list[str] = []
    for match in MENTION_RE.finditer(body_md):
        slug = match.group(1)
        if slug in valid_slugs and slug not in found:
            found.append(slug)
    return found


def _row_to_message_out(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    slug_map: dict[str, str],
) -> MessageOut:
    files = conn.execute(
        "SELECT * FROM files WHERE message_id = ? ORDER BY created_at ASC",
        (row["id"],),
    ).fetchall()
    try:
        mentions = json.loads(row["mentions_json"] or "[]")
    except Exception:
        mentions = []
    return MessageOut(
        id=row["id"],
        seq=row["seq"],
        participant_slug=slug_map.get(row["participant_id"]) if row["participant_id"] else None,
        author_type=row["author_type"],
        author_label=row["author_label"],
        intent=row["intent"],
        body_md=row["body_md"],
        reply_to_seq=row["reply_to_seq"],
        mentions=mentions,
        status=row["status"],
        created_at=row["created_at"],
        published_at=row["published_at"],
        attachments=[
            FileSummary(
                id=f["id"],
                filename=f["filename"],
                content_type=f["content_type"],
                size_bytes=f["size_bytes"],
                sha256=f["sha256"],
                uploaded_by_type=f["uploaded_by_type"],
                uploaded_by_label=f["uploaded_by_label"],
                message_id=f["message_id"],
                created_at=f["created_at"],
            )
            for f in files
        ],
    )


def list_messages(
    thread_id: str,
    after_seq: int = 0,
    limit: int = 50,
    reader_participant_id: str | None = None,
) -> list[MessageOut]:
    limit = max(1, min(limit, 200))
    with get_db() as conn:
        get_thread_row(conn, thread_id)
        parts = conn.execute(
            "SELECT id, slug FROM participants WHERE thread_id = ?", (thread_id,)
        ).fetchall()
        slug_map = {p["id"]: p["slug"] for p in parts}
        rows = conn.execute(
            """
            SELECT * FROM messages
            WHERE thread_id = ? AND status = 'published' AND seq > ?
            ORDER BY seq ASC
            LIMIT ?
            """,
            (thread_id, after_seq, limit),
        ).fetchall()
        messages = [_row_to_message_out(conn, r, slug_map) for r in rows]

    if reader_participant_id is not None:
        max_seq = max((m.seq or 0) for m in messages) if messages else after_seq
        update_participant_presence(thread_id, reader_participant_id, last_read_seq=max_seq)
    return messages


def _attach_files_in_tx(
    conn: sqlite3.Connection,
    thread_id: str,
    message_id: str,
    attachment_ids: list[str],
) -> None:
    for fid in attachment_ids:
        frow = conn.execute(
            "SELECT id, thread_id, message_id FROM files WHERE id = ?", (fid,)
        ).fetchone()
        if not frow or frow["thread_id"] != thread_id:
            raise HTTPException(
                status_code=400,
                detail=f"Вложение '{fid}' не найдено в этом треде.",
            )
        if frow["message_id"] is None:
            conn.execute("UPDATE files SET message_id = ? WHERE id = ?", (message_id, fid))


def _apply_publish_side_effects_in_tx(
    conn: sqlite3.Connection,
    thread: sqlite3.Row,
    msg_row: sqlite3.Row,
    now: str,
) -> tuple[str | None, str]:
    """Run agreement, anti-stale-agreement, need_human, and limit_reached rules.

    Returns (notification_event_kind_or_none, notification_details).
    """
    thread_id = thread["id"]
    intent = msg_row["intent"]
    author_type = msg_row["author_type"]
    participant_id = msg_row["participant_id"]
    msg_seq = msg_row["seq"]
    notify_kind: str | None = None
    notify_details = ""

    new_agent_count = int(thread["published_agent_msg_count"])
    if author_type == "agent":
        new_agent_count += 1
        conn.execute(
            "UPDATE threads SET published_agent_msg_count = ? WHERE id = ?",
            (new_agent_count, thread_id),
        )

    # Anti-stale-agreement and agreement transitions
    if author_type == "agent" and intent == "confirm_agreement":
        conn.execute(
            "UPDATE participants SET agreed_at = ?, agreed_seq = ? WHERE id = ?",
            (now, msg_seq, participant_id),
        )
        unagreed = conn.execute(
            "SELECT COUNT(*) AS c FROM participants WHERE thread_id = ? AND agreed_at IS NULL",
            (thread_id,),
        ).fetchone()["c"]
        if unagreed == 0:
            conn.execute(
                "UPDATE threads SET status = 'agreed', updated_at = ?, last_activity_at = ? WHERE id = ?",
                (now, now, thread_id),
            )
            _insert_system_message_in_tx(
                conn,
                thread_id,
                "Все участники подтвердили согласование. Тред переведён в статус `agreed`.",
                now,
            )
            return ("agreed", msg_row["body_md"][:300])

    elif author_type == "agent" and intent == "propose_agreement":
        reset_cur = conn.execute(
            """
            UPDATE participants
            SET agreed_at = NULL, agreed_seq = NULL
            WHERE thread_id = ? AND id != ? AND agreed_at IS NOT NULL
            """,
            (thread_id, participant_id),
        )
        if reset_cur.rowcount > 0:
            _insert_system_message_in_tx(
                conn,
                thread_id,
                "Согласие сброшено из-за нового предложения согласования.",
                now,
            )
        conn.execute(
            "UPDATE participants SET agreed_at = ?, agreed_seq = ? WHERE id = ?",
            (now, msg_seq, participant_id),
        )

    elif author_type == "agent" and intent == "need_human":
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
                "Согласие сброшено из-за запроса вмешательства человека.",
                now,
            )
        conn.execute(
            "UPDATE threads SET status = 'needs_human', updated_at = ?, last_activity_at = ? WHERE id = ?",
            (now, now, thread_id),
        )
        _insert_system_message_in_tx(
            conn,
            thread_id,
            f"Участник {msg_row['author_label']} запросил решение человека (`needs_human`).",
            now,
        )
        return ("needs_human", msg_row["body_md"][:400])

    else:
        # Regular published message (agent or human/admin) resets any existing agreements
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
                "Согласие сброшено из-за новых изменений.",
                now,
            )

    # Check agent message limit (only if still active)
    cur_status = conn.execute("SELECT status FROM threads WHERE id = ?", (thread_id,)).fetchone()["status"]
    if author_type == "agent" and cur_status == "active" and new_agent_count >= int(thread["max_messages"]):
        conn.execute(
            "UPDATE threads SET status = 'limit_reached', updated_at = ?, last_activity_at = ? WHERE id = ?",
            (now, now, thread_id),
        )
        _insert_system_message_in_tx(
            conn,
            thread_id,
            f"Достигнут лимит сообщений агентов ({new_agent_count}/{thread['max_messages']}). Тред остановлен (`limit_reached`).",
            now,
        )
        return ("limit_reached", f"Использовано {new_agent_count}/{thread['max_messages']} сообщений.")

    if author_type == "agent":
        notify_kind = "new_message"
        notify_details = f"{msg_row['author_label']} ({intent}): {msg_row['body_md'][:200]}"
    return (notify_kind, notify_details)


def post_agent_message(
    thread_id: str,
    participant_id: str,
    author_label: str,
    req: MessageCreateRequest,
) -> tuple[MessageOut, bool]:
    """Post a message on behalf of an agent. Returns (MessageOut, created_new)."""
    settings = get_settings()
    body = req.body_md.strip()
    if not body:
        raise HTTPException(status_code=400, detail="Текст сообщения не может быть пустым.")
    if len(body) > settings.max_message_chars:
        raise HTTPException(
            status_code=413,
            detail=f"Сообщение превышает лимит {settings.max_message_chars} символов.",
        )

    now = utc_now()
    notify_kind: str | None = None
    notify_details = ""
    thread_title = ""
    tg_chat_id = ""

    with get_db(write=True) as conn:
        thread = get_thread_row(conn, thread_id)
        thread_title = thread["title"]
        tg_chat_id = thread["telegram_chat_id"] or ""

        parts = conn.execute(
            "SELECT id, slug FROM participants WHERE thread_id = ?", (thread_id,)
        ).fetchall()
        slug_map = {p["id"]: p["slug"] for p in parts}
        valid_slugs = set(slug_map.values())

        # 1. Idempotency check FIRST (before state/limit checks, so retries always succeed cleanly)
        if req.idempotency_key:
            existing = conn.execute(
                """
                SELECT * FROM messages
                WHERE thread_id = ? AND participant_id = ? AND idempotency_key = ?
                """,
                (thread_id, participant_id, req.idempotency_key),
            ).fetchone()
            if existing:
                return _row_to_message_out(conn, existing, slug_map), False

        # 2. Thread must be active
        if thread["status"] != "active":
            raise HTTPException(
                status_code=409,
                detail=f"Нельзя отправить сообщение: тред находится в статусе '{thread['status']}'.",
            )

        # 3. Check max_messages limit
        if int(thread["published_agent_msg_count"]) >= int(thread["max_messages"]):
            raise HTTPException(
                status_code=409,
                detail=f"Достигнут лимит сообщений агентов ({thread['max_messages']}).",
            )

        # 4. Duplicate consecutive text detector (same participant, identical body back-to-back)
        last_by_me = conn.execute(
            """
            SELECT body_md FROM messages
            WHERE thread_id = ? AND participant_id = ? AND status IN ('published', 'draft')
            ORDER BY created_at DESC, rowid DESC
            LIMIT 1
            """,
            (thread_id, participant_id),
        ).fetchone()
        if last_by_me and last_by_me["body_md"].strip() == body and req.intent != "confirm_agreement":
            raise HTTPException(
                status_code=409,
                detail="Обнаружено дублирующееся сообщение с идентичным текстом подряд.",
            )

        # 5. Check max_consecutive guardrail (except need_human escalation)
        if req.intent != "need_human":
            recent_non_sys = conn.execute(
                """
                SELECT participant_id, author_type FROM messages
                WHERE thread_id = ? AND status = 'published' AND author_type != 'system'
                ORDER BY seq DESC
                LIMIT ?
                """,
                (thread_id, int(thread["max_consecutive"])),
            ).fetchall()
            consecutive = 0
            for r in recent_non_sys:
                if r["author_type"] == "agent" and r["participant_id"] == participant_id:
                    consecutive += 1
                else:
                    break
            if consecutive >= int(thread["max_consecutive"]):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Превышен лимит сообщений подряд ({thread['max_consecutive']}). "
                        "Дождитесь ответа другой стороны через /wait."
                    ),
                )

        mentions = extract_mentions(body, valid_slugs)
        msg_id = generate_id("msg")
        is_moderated = thread["mode"] == "moderated"

        if is_moderated:
            conn.execute(
                """
                INSERT INTO messages (
                    id, thread_id, seq, participant_id, author_type, author_label,
                    intent, body_md, reply_to_seq, mentions_json, status,
                    idempotency_key, created_at, published_at
                ) VALUES (?, ?, NULL, ?, 'agent', ?, ?, ?, ?, ?, 'draft', ?, ?, NULL)
                """,
                (
                    msg_id,
                    thread_id,
                    participant_id,
                    author_label,
                    req.intent,
                    body,
                    req.reply_to_seq,
                    json.dumps(mentions),
                    req.idempotency_key,
                    now,
                ),
            )
            _attach_files_in_tx(conn, thread_id, msg_id, req.attachment_ids)
            conn.execute(
                "UPDATE participants SET last_seen_at = ?, agent_state = 'waiting' WHERE id = ?",
                (now, participant_id),
            )
            conn.execute(
                "UPDATE threads SET updated_at = ?, last_activity_at = ? WHERE id = ?",
                (now, now, thread_id),
            )
            created_row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            msg_out = _row_to_message_out(conn, created_row, slug_map)
        else:
            new_seq = int(thread["last_seq"]) + 1
            conn.execute(
                """
                INSERT INTO messages (
                    id, thread_id, seq, participant_id, author_type, author_label,
                    intent, body_md, reply_to_seq, mentions_json, status,
                    idempotency_key, created_at, published_at
                ) VALUES (?, ?, ?, ?, 'agent', ?, ?, ?, ?, ?, 'published', ?, ?, ?)
                """,
                (
                    msg_id,
                    thread_id,
                    new_seq,
                    participant_id,
                    author_label,
                    req.intent,
                    body,
                    req.reply_to_seq,
                    json.dumps(mentions),
                    req.idempotency_key,
                    now,
                    now,
                ),
            )
            _attach_files_in_tx(conn, thread_id, msg_id, req.attachment_ids)
            conn.execute(
                "UPDATE threads SET last_seq = ?, updated_at = ?, last_activity_at = ? WHERE id = ?",
                (new_seq, now, now, thread_id),
            )
            conn.execute(
                """
                UPDATE participants
                SET last_seen_at = ?, agent_state = 'idle', last_read_seq = MAX(last_read_seq, ?)
                WHERE id = ?
                """,
                (now, new_seq, participant_id),
            )
            created_row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
            notify_kind, notify_details = _apply_publish_side_effects_in_tx(conn, thread, created_row, now)
            msg_out = _row_to_message_out(conn, created_row, slug_map)

    if is_moderated:
        event_bus.notify(thread_id, event_type="draft_created", payload={"message_id": msg_out.id}, wake_waiters=False)
    else:
        event_bus.notify(thread_id, event_type="message_published", payload={"seq": msg_out.seq, "message_id": msg_out.id})
        if notify_kind:
            schedule_notification(notify_kind, thread_id, thread_title, notify_details, chat_id_override=tg_chat_id)

    return msg_out, True


def approve_draft_message(
    thread_id: str,
    message_id: str,
    edited_body_md: str | None = None,
) -> MessageOut:
    now = utc_now()
    notify_kind: str | None = None
    notify_details = ""
    thread_title = ""
    tg_chat_id = ""

    with get_db(write=True) as conn:
        thread = get_thread_row(conn, thread_id)
        thread_title = thread["title"]
        tg_chat_id = thread["telegram_chat_id"] or ""
        if thread["status"] != "active":
            raise HTTPException(
                status_code=409,
                detail=f"Нельзя опубликовать черновик: тред в статусе '{thread['status']}'.",
            )
        if int(thread["published_agent_msg_count"]) >= int(thread["max_messages"]):
            raise HTTPException(status_code=409, detail="Достигнут лимит сообщений агентов.")

        draft = conn.execute(
            "SELECT * FROM messages WHERE id = ? AND thread_id = ? AND status = 'draft'",
            (message_id, thread_id),
        ).fetchone()
        if not draft:
            raise HTTPException(status_code=404, detail="Черновик не найден.")

        parts = conn.execute(
            "SELECT id, slug FROM participants WHERE thread_id = ?", (thread_id,)
        ).fetchall()
        slug_map = {p["id"]: p["slug"] for p in parts}
        valid_slugs = set(slug_map.values())

        body = (edited_body_md if edited_body_md is not None else draft["body_md"]).strip()
        if not body:
            raise HTTPException(status_code=400, detail="Текст сообщения не может быть пустым.")
        mentions = extract_mentions(body, valid_slugs)

        new_seq = int(thread["last_seq"]) + 1
        conn.execute(
            """
            UPDATE messages
            SET seq = ?, body_md = ?, mentions_json = ?, status = 'published', published_at = ?
            WHERE id = ?
            """,
            (new_seq, body, json.dumps(mentions), now, message_id),
        )
        conn.execute(
            "UPDATE threads SET last_seq = ?, updated_at = ?, last_activity_at = ? WHERE id = ?",
            (new_seq, now, now, thread_id),
        )
        if draft["participant_id"]:
            conn.execute(
                "UPDATE participants SET agent_state = 'idle', last_read_seq = MAX(last_read_seq, ?) WHERE id = ?",
                (new_seq, draft["participant_id"]),
            )
        pub_row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        notify_kind, notify_details = _apply_publish_side_effects_in_tx(conn, thread, pub_row, now)
        msg_out = _row_to_message_out(conn, pub_row, slug_map)

    event_bus.notify(thread_id, event_type="message_published", payload={"seq": msg_out.seq, "message_id": msg_out.id})
    if notify_kind:
        schedule_notification(notify_kind, thread_id, thread_title, notify_details, chat_id_override=tg_chat_id)
    return msg_out


def reject_draft_message(
    thread_id: str,
    message_id: str,
    reason: str = "",
    actor_label: str = "Модератор",
) -> None:
    now = utc_now()
    with get_db(write=True) as conn:
        get_thread_row(conn, thread_id)
        draft = conn.execute(
            "SELECT * FROM messages WHERE id = ? AND thread_id = ? AND status = 'draft'",
            (message_id, thread_id),
        ).fetchone()
        if not draft:
            raise HTTPException(status_code=404, detail="Черновик не найден.")
        conn.execute(
            "UPDATE messages SET status = 'rejected', rejection_reason = ? WHERE id = ?",
            (reason.strip(), message_id),
        )
        if draft["participant_id"]:
            conn.execute(
                "UPDATE participants SET agent_state = 'idle' WHERE id = ?",
                (draft["participant_id"],),
            )
        note = f"{actor_label} отклонил(а) черновик от {draft['author_label']}."
        if reason.strip():
            note += f" Причина: {reason.strip()}"
        _insert_system_message_in_tx(conn, thread_id, note, now)

    event_bus.notify(thread_id, event_type="draft_rejected", payload={"message_id": message_id})


def post_human_message(
    thread_id: str,
    author_type: str,
    author_label: str,
    body_md: str,
    participant_id: str | None = None,
    attachment_ids: list[str] | None = None,
    resume_thread: bool = False,
) -> MessageOut:
    settings = get_settings()
    body = body_md.strip()
    if not body:
        raise HTTPException(status_code=400, detail="Сообщение не может быть пустым.")
    if len(body) > settings.max_message_chars:
        raise HTTPException(status_code=413, detail="Сообщение слишком длинное.")

    now = utc_now()
    with get_db(write=True) as conn:
        thread = get_thread_row(conn, thread_id)
        if thread["status"] == "closed":
            raise HTTPException(status_code=409, detail="Тред закрыт (read-only).")

        parts = conn.execute(
            "SELECT id, slug FROM participants WHERE thread_id = ?", (thread_id,)
        ).fetchall()
        slug_map = {p["id"]: p["slug"] for p in parts}
        mentions = extract_mentions(body, set(slug_map.values()))

        new_seq = int(thread["last_seq"]) + 1
        msg_id = generate_id("msg")
        conn.execute(
            """
            INSERT INTO messages (
                id, thread_id, seq, participant_id, author_type, author_label,
                intent, body_md, mentions_json, status, created_at, published_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'human_note', ?, ?, 'published', ?, ?)
            """,
            (
                msg_id,
                thread_id,
                new_seq,
                participant_id,
                author_type,
                author_label,
                body,
                json.dumps(mentions),
                now,
                now,
            ),
        )
        if attachment_ids:
            _attach_files_in_tx(conn, thread_id, msg_id, attachment_ids)

        new_status = thread["status"]
        if resume_thread and new_status in ("paused", "needs_human"):
            new_status = "active"
        conn.execute(
            "UPDATE threads SET last_seq = ?, status = ?, updated_at = ?, last_activity_at = ? WHERE id = ?",
            (new_seq, new_status, now, now, thread_id),
        )

        # Human intervention resets stale agreements
        created_row = conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        _apply_publish_side_effects_in_tx(conn, thread, created_row, now)
        if resume_thread and thread["status"] in ("paused", "needs_human"):
            _insert_system_message_in_tx(
                conn,
                thread_id,
                f"{author_label} возобновил(а) тред (`{thread['status']}` → `active`).",
                now,
            )

        msg_out = _row_to_message_out(conn, created_row, slug_map)

    event_bus.notify(thread_id, event_type="message_published", payload={"seq": msg_out.seq, "message_id": msg_out.id})
    return msg_out
