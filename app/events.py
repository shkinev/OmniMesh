from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any


@dataclass
class _ThreadChannel:
    rev: int = 0
    last_event_type: str = "init"
    event: asyncio.Event = field(default_factory=asyncio.Event)
    sse_subscribers: set[asyncio.Queue[dict[str, Any]]] = field(default_factory=set)


class EventBus:
    """In-memory per-thread event bus for long-polling (/wait) and SSE streams.

    Requires single-worker Uvicorn (--workers 1).
    """

    def __init__(self) -> None:
        self._channels: dict[str, _ThreadChannel] = defaultdict(_ThreadChannel)

    def current_rev(self, thread_id: str) -> int:
        return self._channels[thread_id].rev

    def notify(
        self,
        thread_id: str,
        event_type: str = "update",
        payload: dict[str, Any] | None = None,
        wake_waiters: bool = True,
    ) -> int:
        ch = self._channels[thread_id]
        if wake_waiters:
            ch.rev += 1
            ch.last_event_type = event_type
            # Wake all long-poll waiters and replace event for future waiters
            old_event = ch.event
            ch.event = asyncio.Event()
            old_event.set()

        msg = {"type": event_type, "rev": ch.rev, "payload": payload or {}}
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in list(ch.sse_subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            ch.sse_subscribers.discard(q)
        return ch.rev

    async def wait_for_change(self, thread_id: str, seen_rev: int, timeout: float) -> bool:
        """Wait until thread rev advances past seen_rev or timeout expires.

        Returns True if a change occurred, False if timed out.
        """
        ch = self._channels[thread_id]
        if ch.rev > seen_rev:
            return True
        ev = ch.event
        if ch.rev > seen_rev:
            return True
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return ch.rev > seen_rev

    def subscribe_sse(self, thread_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        self._channels[thread_id].sse_subscribers.add(q)
        return q

    def unsubscribe_sse(self, thread_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        ch = self._channels.get(thread_id)
        if ch:
            ch.sse_subscribers.discard(q)

    def reset(self) -> None:
        self._channels.clear()


event_bus = EventBus()
