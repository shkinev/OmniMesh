from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from app.config import get_settings


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS threads (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description_md TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            mode TEXT NOT NULL DEFAULT 'direct',
            max_messages INTEGER NOT NULL DEFAULT 20,
            max_consecutive INTEGER NOT NULL DEFAULT 2,
            idle_timeout_min INTEGER NOT NULL DEFAULT 15,
            allow_collab_control INTEGER NOT NULL DEFAULT 1,
            published_agent_msg_count INTEGER NOT NULL DEFAULT 0,
            last_seq INTEGER NOT NULL DEFAULT 0,
            telegram_chat_id TEXT NOT NULL DEFAULT '',
            last_activity_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS participants (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
            slug TEXT NOT NULL,
            display_name TEXT NOT NULL,
            role_brief TEXT NOT NULL DEFAULT '',
            starts_first INTEGER NOT NULL DEFAULT 0,
            agent_token_hash TEXT NOT NULL UNIQUE,
            agent_token_enc TEXT NOT NULL,
            human_token_hash TEXT NOT NULL UNIQUE,
            human_token_enc TEXT NOT NULL,
            agreed_at TEXT NULL,
            agreed_seq INTEGER NULL,
            last_seen_at TEXT NULL,
            agent_state TEXT NOT NULL DEFAULT 'idle',
            last_read_seq INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(thread_id, slug)
        );

        CREATE INDEX IF NOT EXISTS idx_participants_thread ON participants(thread_id);

        CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
            seq INTEGER NULL,
            participant_id TEXT NULL REFERENCES participants(id) ON DELETE SET NULL,
            author_type TEXT NOT NULL,
            author_label TEXT NOT NULL,
            intent TEXT NOT NULL DEFAULT 'answer',
            body_md TEXT NOT NULL,
            reply_to_seq INTEGER NULL,
            mentions_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'published',
            rejection_reason TEXT NULL,
            idempotency_key TEXT NULL,
            created_at TEXT NOT NULL,
            published_at TEXT NULL,
            UNIQUE(thread_id, seq)
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_idempotency
            ON messages(thread_id, participant_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL;

        CREATE INDEX IF NOT EXISTS idx_messages_thread_status_seq
            ON messages(thread_id, status, seq);

        CREATE TABLE IF NOT EXISTS files (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
            message_id TEXT NULL REFERENCES messages(id) ON DELETE SET NULL,
            uploaded_by_type TEXT NOT NULL,
            uploaded_by_label TEXT NOT NULL,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            storage_path TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_files_thread ON files(thread_id);
        CREATE INDEX IF NOT EXISTS idx_files_message ON files(message_id);

        CREATE TABLE IF NOT EXISTS contracts (
            id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            current_version INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            UNIQUE(thread_id, name)
        );

        CREATE TABLE IF NOT EXISTS contract_versions (
            id TEXT PRIMARY KEY,
            contract_id TEXT NOT NULL REFERENCES contracts(id) ON DELETE CASCADE,
            version INTEGER NOT NULL,
            content_md TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            change_summary TEXT NOT NULL DEFAULT '',
            author_type TEXT NOT NULL,
            author_label TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(contract_id, version)
        );

        CREATE TABLE IF NOT EXISTS presets (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            slug TEXT NOT NULL,
            display_name TEXT NOT NULL,
            role_brief TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        """,
    ),
    (
        2,
        """
        CREATE TABLE IF NOT EXISTS shares (
            id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL UNIQUE,
            token_enc TEXT NOT NULL,
            thread_id TEXT NULL REFERENCES threads(id) ON DELETE SET NULL,
            title TEXT NOT NULL,
            filename TEXT NOT NULL,
            format TEXT NOT NULL,
            storage_path TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            max_views INTEGER NULL,
            views_count INTEGER NOT NULL DEFAULT 0,
            expires_at TEXT NOT NULL,
            revoked_at TEXT NULL,
            created_by_type TEXT NOT NULL,
            created_by_label TEXT NOT NULL,
            last_viewed_at TEXT NULL,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_shares_expires ON shares(expires_at);
        CREATE INDEX IF NOT EXISTS idx_shares_thread ON shares(thread_id);
        CREATE INDEX IF NOT EXISTS idx_shares_created ON shares(created_at DESC);

        CREATE TABLE IF NOT EXISTS share_api_keys (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            key_hash TEXT NOT NULL UNIQUE,
            key_prefix TEXT NOT NULL,
            last_used_at TEXT NULL,
            revoked_at TEXT NULL,
            created_at TEXT NOT NULL
        );
        """,
    ),
    (
        3,
        """
        ALTER TABLE shares ADD COLUMN created_by_key_id TEXT NULL REFERENCES share_api_keys(id) ON DELETE SET NULL;
        CREATE INDEX IF NOT EXISTS idx_shares_key_id ON shares(created_by_key_id);
        """,
    ),
]


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def get_db(write: bool = False) -> Iterator[sqlite3.Connection]:
    """Short-lived SQLite connection context manager. Never hold across await."""
    settings = get_settings()
    conn = _connect(settings.db_path)
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE;")
        yield conn
        if write:
            conn.commit()
    except Exception:
        if write and conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    settings = get_settings()
    settings.data_path.mkdir(parents=True, exist_ok=True)
    settings.files_dir.mkdir(parents=True, exist_ok=True)
    settings.shares_dir.mkdir(parents=True, exist_ok=True)

    conn = _connect(settings.db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            );
            """
        )
        applied = {
            row["version"]
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        for version, sql in MIGRATIONS:
            if version not in applied:
                conn.executescript(sql)
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, utc_now()),
                )
                conn.commit()
    finally:
        conn.close()
