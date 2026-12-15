from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger("omnimesh.notify")

_last_msg_notify: dict[str, float] = {}
_main_loop: asyncio.AbstractEventLoop | None = None


def set_main_event_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    global _main_loop
    _main_loop = loop


async def _send_telegram(text: str, chat_id_override: str = "") -> None:
    settings = get_settings()
    token = settings.telegram_bot_token.strip()
    chat_id = (chat_id_override or settings.telegram_chat_id).strip()
    if not token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code >= 400:
                logger.warning("Telegram notification failed: %s %s", resp.status_code, resp.text[:200])
    except Exception as exc:
        logger.warning("Telegram notification error: %s", exc)


def schedule_notification(
    event_kind: str,
    thread_id: str,
    thread_title: str,
    details: str = "",
    chat_id_override: str = "",
) -> None:
    """Fire-and-forget best-effort Telegram notification."""
    settings = get_settings()
    if not settings.telegram_bot_token.strip():
        return
    if not (chat_id_override or settings.telegram_chat_id).strip():
        return

    if event_kind == "new_message":
        if not settings.telegram_notify_new_messages:
            return
        now = time.monotonic()
        last = _last_msg_notify.get(thread_id, 0.0)
        if now - last < settings.telegram_msg_throttle_sec:
            return
        _last_msg_notify[thread_id] = now

    base_url = settings.clean_base_url
    link = f"{base_url}/threads/{thread_id}"
    prefix_map = {
        "needs_human": "🙋 OmniMesh: требуется решение человека",
        "agreed": "✅ OmniMesh: согласование завершено (agreed)",
        "limit_reached": "⚠️ OmniMesh: достигнут лимит сообщений",
        "new_message": "💬 OmniMesh: новое сообщение",
    }
    header = prefix_map.get(event_kind, f"ℹ️ OmniMesh: {event_kind}")
    lines = [header, f"Тред: {thread_title} ({thread_id})"]
    if details:
        snippet = details.strip()
        if len(snippet) > 500:
            snippet = snippet[:497] + "..."
        lines.append(snippet)
    lines.append(f"Открыть: {link}")
    text = "\n".join(lines)

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_send_telegram(text, chat_id_override=chat_id_override))
    except RuntimeError:
        if _main_loop is not None and _main_loop.is_running():
            asyncio.run_coroutine_threadsafe(
                _send_telegram(text, chat_id_override=chat_id_override),
                _main_loop,
            )


def reset_notify_throttle() -> None:
    _last_msg_notify.clear()
