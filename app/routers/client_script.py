from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

router = APIRouter(tags=["Client"])

CLIENT_SCRIPT_PATH = Path(__file__).resolve().parent.parent.parent / "client" / "omnimesh.py"


@router.get("/client/omnimesh.py")
def get_cli_client() -> PlainTextResponse:
    if not CLIENT_SCRIPT_PATH.is_file():
        raise HTTPException(status_code=404, detail="CLI-скрипт не найден.")
    content = CLIENT_SCRIPT_PATH.read_text(encoding="utf-8")
    return PlainTextResponse(
        content=content,
        media_type="text/x-python; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "Content-Disposition": 'inline; filename="omnimesh.py"',
        },
    )
