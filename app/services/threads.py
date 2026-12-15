from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import HTTPException

from app.db import get_db, utc_now
from app.events import event_bus
from app.models import (
    ContractSummary,
    FileSummary,
    ParticipantPublic,
    ThreadCreate,
    ThreadStateResponse,
    ThreadSummary,
)
from app.security import (
    decrypt_token,
    encrypt_token,
    generate_agent_token,
    generate_human_token,
    generate_id,
    hash_token,
)


def create_thread(data: ThreadCreate) -> dict[str, Any]:
    now = utc_now()
    thread_id = generate_id("thr")

    # Ensure at least one participant starts first
    has_starter = any(p.starts_first for p in data.participants)
    participants_out: list[dict[str, Any]] = []

    with get_db(write=True) as conn:
        conn.execute(
            """
            INSERT INTO threads (
                id, title, description_md, status, mode,
                max_messages, max_consecutive, idle_timeout_min,
                allow_collab_control, published_agent_msg_count, last_seq,
                telegram_chat_id, last_activity_at, created_at, updated_at
            ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)
            """,
            (
                thread_id,
                data.title.strip(),
                data.description_md.strip(),
                data.mode,
                data.max_messages,
                data.max_consecutive,
                data.idle_timeout_min,
                1 if data.allow_collab_control else 0,
                data.telegram_chat_id.strip(),
                now,
                now,
                now,
            ),
        )

        for idx, p in enumerate(data.participants):
            pid = generate_id("prt")
            agent_token = generate_agent_token()
            human_token = generate_human_token()
            starts_first = 1 if (p.starts_first or (not has_starter and idx == 0)) else 0

            conn.execute(
                """
                INSERT INTO participants (
                    id, thread_id, slug, display_name, role_brief, starts_first,
                    agent_token_hash, agent_token_enc, human_token_hash, human_token_enc,
                    agent_state, last_read_seq, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'idle', 0, ?)
                """,
                (
                    pid,
                    thread_id,
                    p.slug,
                    p.display_name.strip(),
                    p.role_brief.strip(),
                    starts_first,
                    hash_token(agent_token),
                    encrypt_token(agent_token),
                    hash_token(human_token),
                    encrypt_token(human_token),
                    now,
                ),
            )
            participants_out.append(
                {
                    "id": pid,
                    "slug": p.slug,
                    "display_name": p.display_name.strip(),
                    "role_brief": p.role_brief.strip(),
                    "starts_first": bool(starts_first),
                    "agent_token": agent_token,
                    "human_token": human_token,
                }
            )

    return {
        "id": thread_id,
        "title": data.title.strip(),
        "participants": participants_out,
    }


def list_threads(status_filter: str = "", query: str = "") -> list[dict[str, Any]]:
    sql = "SELECT * FROM threads WHERE 1=1"
    params: list[Any] = []
    if status_filter and status_filter != "all":
        sql += " AND status = ?"
        params.append(status_filter)
    if query.strip():
        sql += " AND (title LIKE ? OR id LIKE ? OR description_md LIKE ?)"
        q = f"%{query.strip()}%"
        params.extend([q, q, q])
    sql += " ORDER BY updated_at DESC"

    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            parts = conn.execute(
                """
                SELECT id, slug, display_name, agreed_at, agent_state, last_seen_at
                FROM participants
                WHERE thread_id = ?
                ORDER BY created_at ASC
                """,
                (row["id"],),
            ).fetchall()
            draft_count = conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE thread_id = ? AND status = 'draft'",
                (row["id"],),
            ).fetchone()["c"]
            d = dict(row)
            d["participants"] = [dict(p) for p in parts]
            d["draft_count"] = draft_count
            result.append(d)
        return result


def get_thread_row(conn: sqlite3.Connection, thread_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Тред не найден.")
    return row


def get_thread_details(thread_id: str, include_secrets: bool = False) -> dict[str, Any]:
    with get_db() as conn:
        thread = get_thread_row(conn, thread_id)
        parts = conn.execute(
            "SELECT * FROM participants WHERE thread_id = ? ORDER BY created_at ASC",
            (thread_id,),
        ).fetchall()
        contracts = conn.execute(
            "SELECT id, name, current_version, updated_at FROM contracts WHERE thread_id = ? ORDER BY name ASC",
            (thread_id,),
        ).fetchall()
        files = conn.execute(
            "SELECT * FROM files WHERE thread_id = ? ORDER BY created_at ASC",
            (thread_id,),
        ).fetchall()
        drafts = conn.execute(
            """
            SELECT m.*, p.slug AS participant_slug
            FROM messages m
            LEFT JOIN participants p ON p.id = m.participant_id
            WHERE m.thread_id = ? AND m.status = 'draft'
            ORDER BY m.created_at ASC
            """,
            (thread_id,),
        ).fetchall()

    part_list: list[dict[str, Any]] = []
    for p in parts:
        pd = {
            "id": p["id"],
            "slug": p["slug"],
            "display_name": p["display_name"],
            "role_brief": p["role_brief"],
            "starts_first": bool(p["starts_first"]),
            "agreed": p["agreed_at"] is not None,
            "agreed_at": p["agreed_at"],
            "agreed_seq": p["agreed_seq"],
            "agent_state": p["agent_state"],
            "last_seen_at": p["last_seen_at"],
            "last_read_seq": p["last_read_seq"],
        }
        if include_secrets:
            pd["agent_token"] = decrypt_token(p["agent_token_enc"])
            pd["human_token"] = decrypt_token(p["human_token_enc"])
        part_list.append(pd)

    return {
        "thread": dict(thread),
        "participants": part_list,
        "contracts": [dict(c) for c in contracts],
        "files": [dict(f) for f in files],
        "drafts": [dict(d) for d in drafts],
    }


def update_participant_presence(
    thread_id: str,
    participant_id: str,
    agent_state: str | None = None,
    last_read_seq: int | None = None,
) -> None:
    now = utc_now()
    with get_db(write=True) as conn:
        if agent_state is not None and last_read_seq is not None:
            conn.execute(
                """
                UPDATE participants
                SET last_seen_at = ?, agent_state = ?, last_read_seq = MAX(last_read_seq, ?)
                WHERE id = ? AND thread_id = ?
                """,
                (now, agent_state, last_read_seq, participant_id, thread_id),
            )
        elif agent_state is not None:
            conn.execute(
                """
                UPDATE participants
                SET last_seen_at = ?, agent_state = ?
                WHERE id = ? AND thread_id = ?
                """,
                (now, agent_state, participant_id, thread_id),
            )
        elif last_read_seq is not None:
            conn.execute(
                """
                UPDATE participants
                SET last_seen_at = ?, last_read_seq = MAX(last_read_seq, ?)
                WHERE id = ? AND thread_id = ?
                """,
                (now, last_read_seq, participant_id, thread_id),
            )
        else:
            conn.execute(
                "UPDATE participants SET last_seen_at = ? WHERE id = ? AND thread_id = ?",
                (now, participant_id, thread_id),
            )
    event_bus.notify(
        thread_id,
        event_type="presence",
        payload={"participant_id": participant_id, "agent_state": agent_state},
        wake_waiters=False,
    )


def compute_next_action(
    thread: sqlite3.Row,
    me: sqlite3.Row,
    participants: list[sqlite3.Row],
    last_non_sys_msg: sqlite3.Row | None,
    contracts: list[sqlite3.Row],
    has_pending_draft: bool = False,
) -> tuple[str, str]:
    status_val = thread["status"]
    if status_val == "agreed":
        return (
            "stop_agreed",
            "Все участники подтвердили согласование. Подготовьте краткую сводку для разработчика и завершите сессию.",
        )
    if status_val == "needs_human":
        return (
            "stop_needs_human",
            "Тред ожидает решения человека (needs_human). Сообщите суть вопроса разработчику и остановитесь.",
        )
    if status_val == "paused":
        return (
            "stop_paused",
            "Тред поставлен на паузу человеком. Остановитесь и сообщите разработчику.",
        )
    if status_val == "limit_reached":
        return (
            "stop_limit_reached",
            f"Достигнут лимит сообщений агентов ({thread['published_agent_msg_count']}/{thread['max_messages']}). Сделайте сводку и остановитесь.",
        )
    if status_val == "closed":
        return (
            "stop_closed",
            "Тред окончательно закрыт администратором.",
        )

    if has_pending_draft:
        return (
            "wait",
            "Ваше сообщение в режиме премодерации ожидает одобрения человека.",
        )

    # Active thread
    if last_non_sys_msg is None:
        if me["starts_first"]:
            return (
                "reply_now",
                "Вы назначены начать обсуждение первым. Ознакомьтесь с брифом и отправьте стартовое сообщение.",
            )
        starters = [p["slug"] for p in participants if p["starts_first"]]
        if not starters and participants and participants[0]["id"] == me["id"]:
            return (
                "reply_now",
                "Сообщений ещё нет. Начните обсуждение по брифу.",
            )
        starter_label = ", ".join(starters) if starters else (participants[0]["slug"] if participants else "другой стороны")
        return (
            "wait",
            f"Ожидайте стартовое сообщение от участника '{starter_label}'.",
        )

    author_type = last_non_sys_msg["author_type"]
    msg_seq = last_non_sys_msg["seq"]
    msg_intent = last_non_sys_msg["intent"]
    try:
        mentions = json.loads(last_non_sys_msg["mentions_json"] or "[]")
    except Exception:
        mentions = []

    contract_hint = ""
    if contracts:
        latest_c = max(contracts, key=lambda c: c["updated_at"])
        contract_hint = f" Актуальный контракт: {latest_c['name']} v{latest_c['current_version']}."

    if author_type in ("human", "admin"):
        if mentions and me["slug"] not in mentions:
            return (
                "wait",
                f"Человек (#{msg_seq}) обратился к {', '.join('@' + m for m in mentions)}. Ожидайте ответа.",
            )
        return (
            "reply_now",
            f"Человек ({last_non_sys_msg['author_label']}) прислал сообщение #{msg_seq}. Учтите комментарий и ответьте.{contract_hint}",
        )

    # Last non-system message was from an agent
    if last_non_sys_msg["participant_id"] == me["id"]:
        other_slugs = [p["slug"] for p in participants if p["id"] != me["id"]]
        return (
            "wait",
            f"Последнее сообщение #{msg_seq} отправили вы. Ожидайте ответ от {', '.join(other_slugs)}.",
        )

    # Another agent spoke last
    sender_slug = next(
        (p["slug"] for p in participants if p["id"] == last_non_sys_msg["participant_id"]),
        last_non_sys_msg["author_label"],
    )

    if len(participants) >= 3 and mentions and me["slug"] not in mentions and msg_intent != "propose_agreement":
        return (
            "wait",
            f"Участник '{sender_slug}' (#{msg_seq}) адресовал сообщение {', '.join('@' + m for m in mentions)}. Ожидайте своей очереди.",
        )

    if me["agreed_at"] is not None and msg_intent == "confirm_agreement":
        unagreed = [p["slug"] for p in participants if p["agreed_at"] is None]
        if unagreed:
            return (
                "wait",
                f"Вы уже подтвердили согласие; ожидаем подтверждения от {', '.join(unagreed)}.",
            )

    if msg_intent == "propose_agreement":
        return (
            "reply_now",
            f"Участник '{sender_slug}' прислал сообщение #{msg_seq} (propose_agreement). Проверьте итог и ответьте либо подтвердите согласование (confirm_agreement).{contract_hint}",
        )

    return (
        "reply_now",
        f"Участник '{sender_slug}' прислал сообщение #{msg_seq} ({msg_intent}). Изучите и ответьте.{contract_hint}",
    )


def build_agent_state(thread_id: str, participant_id: str, touch_presence: bool = True) -> ThreadStateResponse:
    if touch_presence:
        update_participant_presence(thread_id, participant_id)

    with get_db() as conn:
        thread = get_thread_row(conn, thread_id)
        participants = conn.execute(
            "SELECT * FROM participants WHERE thread_id = ? ORDER BY created_at ASC",
            (thread_id,),
        ).fetchall()
        me = next((p for p in participants if p["id"] == participant_id), None)
        if not me:
            raise HTTPException(status_code=404, detail="Участник не найден.")

        last_non_sys = conn.execute(
            """
            SELECT * FROM messages
            WHERE thread_id = ? AND status = 'published' AND author_type != 'system'
            ORDER BY seq DESC
            LIMIT 1
            """,
            (thread_id,),
        ).fetchone()

        contracts = conn.execute(
            "SELECT * FROM contracts WHERE thread_id = ? ORDER BY name ASC",
            (thread_id,),
        ).fetchall()

        files = conn.execute(
            "SELECT * FROM files WHERE thread_id = ? ORDER BY created_at ASC",
            (thread_id,),
        ).fetchall()

        pending_draft = conn.execute(
            """
            SELECT 1 FROM messages
            WHERE thread_id = ? AND participant_id = ? AND status = 'draft'
            LIMIT 1
            """,
            (thread_id, participant_id),
        ).fetchone()

    next_action, next_action_reason = compute_next_action(
        thread=thread,
        me=me,
        participants=participants,
        last_non_sys_msg=last_non_sys,
        contracts=contracts,
        has_pending_draft=pending_draft is not None,
    )

    return ThreadStateResponse(
        thread=ThreadSummary(
            id=thread["id"],
            title=thread["title"],
            description_md=thread["description_md"],
            status=thread["status"],
            mode=thread["mode"],
            last_seq=thread["last_seq"],
            messages_used=thread["published_agent_msg_count"],
            max_messages=thread["max_messages"],
            max_consecutive=thread["max_consecutive"],
            idle_timeout_min=thread["idle_timeout_min"],
            allow_collab_control=bool(thread["allow_collab_control"]),
        ),
        me={
            "id": me["id"],
            "slug": me["slug"],
            "display_name": me["display_name"],
            "role_brief": me["role_brief"],
            "agreed": me["agreed_at"] is not None,
            "agreed_at": me["agreed_at"],
            "agreed_seq": me["agreed_seq"],
        },
        participants=[
            ParticipantPublic(
                id=p["id"],
                slug=p["slug"],
                display_name=p["display_name"],
                role_brief=p["role_brief"],
                starts_first=bool(p["starts_first"]),
                agreed=p["agreed_at"] is not None,
                agreed_at=p["agreed_at"],
                agreed_seq=p["agreed_seq"],
                agent_state=p["agent_state"],
                last_seen_at=p["last_seen_at"],
            )
            for p in participants
        ],
        contracts=[
            ContractSummary(
                name=c["name"],
                version=c["current_version"],
                updated_at=c["updated_at"],
            )
            for c in contracts
        ],
        files=[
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
        next_action=next_action,
        next_action_reason=next_action_reason,
    )


def _insert_system_message_in_tx(conn: sqlite3.Connection, thread_id: str, body_md: str, now: str) -> int:
    row = conn.execute("SELECT last_seq FROM threads WHERE id = ?", (thread_id,)).fetchone()
    new_seq = int(row["last_seq"]) + 1
    msg_id = generate_id("msg")
    conn.execute(
        """
        INSERT INTO messages (
            id, thread_id, seq, participant_id, author_type, author_label,
            intent, body_md, status, created_at, published_at
        ) VALUES (?, ?, ?, NULL, 'system', 'Система', 'system', ?, 'published', ?, ?)
        """,
        (msg_id, thread_id, new_seq, body_md, now, now),
    )
    conn.execute(
        "UPDATE threads SET last_seq = ?, updated_at = ?, last_activity_at = ? WHERE id = ?",
        (new_seq, now, now, thread_id),
    )
    return new_seq


def set_thread_status(
    thread_id: str,
    new_status: str,
    actor_label: str,
    reason: str = "",
) -> dict[str, Any]:
    now = utc_now()
    with get_db(write=True) as conn:
        thread = get_thread_row(conn, thread_id)
        old_status = thread["status"]
        if old_status == "closed" and new_status != "closed":
            raise HTTPException(status_code=409, detail="Закрытый тред нельзя вернуть в работу.")

        conn.execute(
            "UPDATE threads SET status = ?, updated_at = ?, last_activity_at = ? WHERE id = ?",
            (new_status, now, now, thread_id),
        )
        # Reopening an agreed thread resets agreements so participants re-confirm after changes
        if old_status == "agreed" and new_status == "active":
            conn.execute(
                "UPDATE participants SET agreed_at = NULL, agreed_seq = NULL WHERE thread_id = ?",
                (thread_id,),
            )

        msg_text = reason or f"{actor_label} изменил(а) статус треда: `{old_status}` → `{new_status}`."
        _insert_system_message_in_tx(conn, thread_id, msg_text, now)

    event_bus.notify(thread_id, event_type="status_changed", payload={"status": new_status})
    return {"thread_id": thread_id, "status": new_status}


def extend_thread_limit(thread_id: str, add_messages: int, actor_label: str) -> dict[str, Any]:
    if add_messages < 1 or add_messages > 100:
        raise HTTPException(status_code=400, detail="Можно добавить от 1 до 100 сообщений.")
    now = utc_now()
    with get_db(write=True) as conn:
        thread = get_thread_row(conn, thread_id)
        if thread["status"] == "closed":
            raise HTTPException(status_code=409, detail="Тред закрыт.")
        new_max = min(500, int(thread["max_messages"]) + add_messages)
        new_status = thread["status"]
        if new_status == "limit_reached" and int(thread["published_agent_msg_count"]) < new_max:
            new_status = "active"
        conn.execute(
            """
            UPDATE threads
            SET max_messages = ?, status = ?, updated_at = ?, last_activity_at = ?
            WHERE id = ?
            """,
            (new_max, new_status, now, now, thread_id),
        )
        _insert_system_message_in_tx(
            conn,
            thread_id,
            f"{actor_label} увеличил(а) лимит сообщений до {new_max}.",
            now,
        )

    event_bus.notify(thread_id, event_type="limit_extended", payload={"max_messages": new_max, "status": new_status})
    return {"thread_id": thread_id, "max_messages": new_max, "status": new_status}


def reissue_participant_token(thread_id: str, participant_id: str, token_kind: str = "agent") -> str:
    now = utc_now()
    with get_db(write=True) as conn:
        row = conn.execute(
            "SELECT id, slug FROM participants WHERE id = ? AND thread_id = ?",
            (participant_id, thread_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Участник не найден.")

        if token_kind == "agent":
            new_token = generate_agent_token()
            conn.execute(
                """
                UPDATE participants
                SET agent_token_hash = ?, agent_token_enc = ?
                WHERE id = ?
                """,
                (hash_token(new_token), encrypt_token(new_token), participant_id),
            )
            _insert_system_message_in_tx(
                conn,
                thread_id,
                f"Токен агента для участника `{row['slug']}` перевыпущен. Старый токен отозван.",
                now,
            )
        elif token_kind == "human":
            new_token = generate_human_token()
            conn.execute(
                """
                UPDATE participants
                SET human_token_hash = ?, human_token_enc = ?
                WHERE id = ?
                """,
                (hash_token(new_token), encrypt_token(new_token), participant_id),
            )
            _insert_system_message_in_tx(
                conn,
                thread_id,
                f"Human-ссылка для участника `{row['slug']}` перевыпущена. Старая ссылка отозвана.",
                now,
            )
        else:
            raise HTTPException(status_code=400, detail="Неизвестный тип токена.")

    event_bus.notify(thread_id, event_type="token_reissued", payload={"participant_id": participant_id})
    return new_token
