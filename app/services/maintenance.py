from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from app.config import get_settings
from app.db import get_db, utc_now
from app.services.shares import purge_expired_shares
from app.services.threads import _insert_system_message_in_tx

logger = logging.getLogger("omnimesh.maintenance")


def run_maintenance_once() -> dict[str, int]:
    """Archive stale threads and delete expired files based on configured TTLs."""
    settings = get_settings()
    archived_threads = 0
    pruned_files = 0
    now_dt = datetime.now(timezone.utc)
    now_iso = utc_now()

    if settings.auto_archive_days > 0:
        cutoff = (
            (now_dt - timedelta(days=settings.auto_archive_days))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        with get_db(write=True) as conn:
            rows = conn.execute(
                """
                SELECT id FROM threads
                WHERE status != 'closed' AND last_activity_at < ?
                """,
                (cutoff,),
            ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE threads SET status = 'closed', updated_at = ? WHERE id = ?",
                    (now_iso, r["id"]),
                )
                _insert_system_message_in_tx(
                    conn,
                    r["id"],
                    f"Тред автоматически закрыт (авто-архивация после {settings.auto_archive_days} дн. неактивности).",
                    now_iso,
                )
                archived_threads += 1

    if settings.file_ttl_days > 0:
        cutoff = (
            (now_dt - timedelta(days=settings.file_ttl_days))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        base_dir = settings.files_dir.resolve()
        with get_db(write=True) as conn:
            rows = conn.execute(
                "SELECT id, storage_path FROM files WHERE created_at < ?",
                (cutoff,),
            ).fetchall()
            for r in rows:
                fpath = (settings.files_dir / r["storage_path"]).resolve()
                if str(fpath).startswith(str(base_dir)) and fpath.is_file():
                    try:
                        fpath.unlink()
                    except OSError:
                        pass
                conn.execute("DELETE FROM files WHERE id = ?", (r["id"],))
                pruned_files += 1

    purged_shares = purge_expired_shares()
    if archived_threads or pruned_files or purged_shares:
        logger.info(
            "Maintenance: archived %d threads, pruned %d files, purged %d expired shares",
            archived_threads,
            pruned_files,
            purged_shares,
        )
    return {
        "archived_threads": archived_threads,
        "pruned_files": pruned_files,
        "purged_shares": purged_shares,
    }


async def maintenance_loop(interval_seconds: int = 3600) -> None:
    while True:
        try:
            run_maintenance_once()
        except Exception as exc:
            logger.warning("Maintenance error: %s", exc)
        await asyncio.sleep(interval_seconds)
