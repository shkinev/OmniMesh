from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import HTTPException

from app.db import get_db, utc_now
from app.models import PresetCreate
from app.security import generate_id


def list_presets() -> list[dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM presets ORDER BY name ASC").fetchall()
    return [dict(r) for r in rows]


def create_preset(data: PresetCreate) -> dict[str, Any]:
    pid = generate_id("prs")
    now = utc_now()
    try:
        with get_db(write=True) as conn:
            conn.execute(
                """
                INSERT INTO presets (id, name, slug, display_name, role_brief, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    data.name.strip(),
                    data.slug.strip(),
                    data.display_name.strip(),
                    data.role_brief.strip(),
                    now,
                ),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"Пресет с именем '{data.name}' уже существует.")
    return {
        "id": pid,
        "name": data.name.strip(),
        "slug": data.slug.strip(),
        "display_name": data.display_name.strip(),
        "role_brief": data.role_brief.strip(),
        "created_at": now,
    }


def delete_preset(preset_id: str) -> None:
    with get_db(write=True) as conn:
        cur = conn.execute("DELETE FROM presets WHERE id = ?", (preset_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Пресет не найден.")
