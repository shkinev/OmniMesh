from __future__ import annotations

import io
import zipfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse

from app.config import get_settings

router = APIRouter(tags=["Client"])

CLIENT_DIR = Path(__file__).resolve().parent.parent.parent / "client"
CLIENT_SCRIPT_PATH = CLIENT_DIR / "omnimesh.py"
SKILL_DIR = CLIENT_DIR / "skill" / "omnimesh-share"


def _effective_base_url(request: Request) -> str:
    settings = get_settings()
    if settings.base_url and settings.base_url != "http://localhost:18090":
        return settings.clean_base_url
    return str(request.base_url).rstrip("/")


def _render_skill_file(rel_path: str, base_url: str) -> str:
    fpath = (SKILL_DIR / rel_path).resolve()
    if not str(fpath).startswith(str(SKILL_DIR.resolve())) or not fpath.is_file():
        raise HTTPException(status_code=404, detail="Файл скила не найден.")
    return fpath.read_text(encoding="utf-8").replace("{{BASE_URL}}", base_url)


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


@router.get("/client/skill/omnimesh-share/SKILL.md")
def get_share_skill_md(request: Request) -> PlainTextResponse:
    base_url = _effective_base_url(request)
    content = _render_skill_file("SKILL.md", base_url)
    return PlainTextResponse(
        content=content,
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/client/skill/omnimesh-share/scripts/publish.py")
def get_share_skill_script(request: Request) -> PlainTextResponse:
    base_url = _effective_base_url(request)
    content = _render_skill_file("scripts/publish.py", base_url)
    return PlainTextResponse(
        content=content,
        media_type="text/x-python; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/client/omnimesh-share.zip")
def get_share_skill_zip(request: Request) -> Response:
    base_url = _effective_base_url(request)
    skill_md = _render_skill_file("SKILL.md", base_url)
    publish_py = _render_skill_file("scripts/publish.py", base_url)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("omnimesh-share/SKILL.md", skill_md.encode("utf-8"))
        zf.writestr("omnimesh-share/scripts/publish.py", publish_py.encode("utf-8"))

    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="omnimesh-share.zip"',
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )
