from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.models import ShareCreateJsonRequest, ShareOut
from app.security import (
    create_csrf_token,
    get_admin_user_or_none,
    hash_token,
    rate_limiter,
    render_safe_markdown,
    verify_csrf_token,
)
from app.services import files as file_svc
from app.services import prompts as prompt_svc
from app.services import shares as share_svc

router = APIRouter(tags=["Shares"])

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["md"] = render_safe_markdown

ROBOTS_HEADER = "noindex, nofollow, noarchive, nosnippet, noimageindex"
NO_CACHE_HEADERS = {
    "X-Robots-Tag": ROBOTS_HEADER,
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}

HTML_SANDBOX_CSP = (
    "sandbox allow-scripts allow-downloads allow-forms "
    "allow-popups allow-popups-to-escape-sandbox allow-modals"
)

BOT_UA_RE = re.compile(
    r"(bot|crawler|spider|preview|telegrambot|slackbot|whatsapp|facebookexternalhit|"
    r"twitterbot|discordbot|linkedinbot|vkshare|pinterest|applebot|googlebot|yandex|bingbot)",
    re.IGNORECASE,
)


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.2f} МБ"


templates.env.filters["bytes"] = _format_bytes


def _effective_base_url(request: Request) -> str:
    settings = get_settings()
    if settings.base_url and settings.base_url != "http://localhost:18090":
        return settings.clean_base_url
    return str(request.base_url).rstrip("/")


def _require_admin_strict(request: Request) -> str:
    user = get_admin_user_or_none(request)
    if not user:
        raise HTTPException(status_code=401, detail="Требуется авторизация администратора.")
    return user


def _require_share_publisher(request: Request) -> tuple[str, str, str, str | None]:
    """Authenticate standalone share publisher via Bearer om_pub_... OR Admin session/X-Admin-Token.

    Returns (created_by_type, created_by_label, rate_limit_key, owner_key_id_or_none).
    """
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[7:].strip()
        key_info = share_svc.resolve_share_api_key(token)
        if key_info:
            return ("api_key", f"API ({key_info['name']})", f"share_key:{key_info['id']}", key_info["id"])
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Недействительный или отозванный API-ключ публикаций.",
        )

    admin_user = get_admin_user_or_none(request)
    if admin_user:
        return ("admin", f"Админ ({admin_user})", f"share_admin:{admin_user}", None)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Требуется Authorization: Bearer <om_pub_...> или авторизация администратора.",
    )


async def parse_share_request(
    request: Request,
    created_by_type: str,
    created_by_label: str,
    thread_id: str | None = None,
    created_by_key_id: str | None = None,
) -> ShareOut:
    """Parse either multipart/form-data or JSON share creation payload."""
    settings = get_settings()
    ct = (request.headers.get("content-type") or "").lower()
    base_url = _effective_base_url(request)

    if "multipart/form-data" in ct:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Поле 'file' обязательно для multipart/form-data.")
        filename = getattr(upload, "filename", None) or "document.html"
        max_bytes = settings.max_file_size_bytes
        raw_bytes = await upload.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Файл превышает максимальный размер {settings.max_file_size_mb} МБ.",
            )
        title = str(form.get("title", "")).strip() or None
        one_time = str(form.get("one_time", "")).lower() in ("1", "true", "yes", "on")
        max_views_raw = str(form.get("max_views", "")).strip()
        ttl_raw = str(form.get("ttl_minutes", "1440")).strip()
        try:
            max_views = int(max_views_raw) if max_views_raw else None
            ttl_minutes = int(ttl_raw) if ttl_raw else 1440
        except ValueError:
            raise HTTPException(status_code=400, detail="max_views и ttl_minutes должны быть целыми числами.")
        return share_svc.create_share(
            filename=filename,
            raw_bytes=raw_bytes,
            created_by_type=created_by_type,
            created_by_label=created_by_label,
            title=title,
            one_time=one_time,
            max_views=max_views,
            ttl_minutes=ttl_minutes,
            thread_id=thread_id,
            created_by_key_id=created_by_key_id,
            base_url=base_url,
        )

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Ожидался JSON или multipart/form-data.")

    req = ShareCreateJsonRequest.model_validate(body)
    raw_bytes = file_svc.decode_json_file_payload(req.content_text, req.content_base64)
    return share_svc.create_share(
        filename=req.filename,
        raw_bytes=raw_bytes,
        created_by_type=created_by_type,
        created_by_label=created_by_label,
        title=req.title,
        one_time=req.one_time,
        max_views=req.max_views,
        ttl_minutes=req.ttl_minutes,
        thread_id=thread_id,
        created_by_key_id=created_by_key_id,
        base_url=base_url,
    )


def _render_share_document(request: Request, meta: dict[str, Any], content_text: str) -> Response:
    if meta["format"] == "html":
        html_out = share_svc.inject_noindex_meta(content_text)
        headers = {
            **NO_CACHE_HEADERS,
            "Content-Security-Policy": HTML_SANDBOX_CSP,
        }
        return Response(
            content=html_out.encode("utf-8"),
            media_type="text/html; charset=utf-8",
            headers=headers,
        )

    # Markdown document rendered safely through nh3
    remaining: int | None = None
    if meta["max_views"] is not None:
        remaining = max(0, int(meta["max_views"]) - int(meta["views_count"]))

    resp = templates.TemplateResponse(
        request,
        "share_md.html",
        {
            "share": meta,
            "content_md": content_text,
            "remaining_views": remaining,
        },
        headers=NO_CACHE_HEADERS,
    )
    return resp


def _render_gone(request: Request, reason: str) -> Response:
    status_code = 404 if reason == "not_found" else 410
    messages = {
        "not_found": "Ссылка не найдена или некорректна.",
        "expired": "Срок жизни этой ссылки истёк.",
        "exhausted": "Лимит просмотров исчерпан (одноразовая ссылка уже была открыта).",
        "revoked": "Ссылка была отозвана автором.",
    }
    return templates.TemplateResponse(
        request,
        "share_gone.html",
        {"reason": reason, "message": messages.get(reason, "Документ недоступен.")},
        status_code=status_code,
        headers=NO_CACHE_HEADERS,
    )


# ---------------------------------------------------------------------------
# Search Engine Blocking: /robots.txt
# ---------------------------------------------------------------------------

@router.get("/robots.txt", include_in_schema=False)
def robots_txt() -> PlainTextResponse:
    return PlainTextResponse(
        "User-agent: *\nDisallow: /\n",
        media_type="text/plain; charset=utf-8",
        headers={"X-Robots-Tag": ROBOTS_HEADER},
    )


# ---------------------------------------------------------------------------
# Public Share Viewing: /s/{token}
# ---------------------------------------------------------------------------

@router.head("/s/{token}", include_in_schema=False)
def head_share(token: str) -> Response:
    st, _meta = share_svc.inspect_share_by_token(token)
    if st == "not_found":
        return Response(status_code=404, headers=NO_CACHE_HEADERS)
    if st != "active":
        return Response(status_code=410, headers=NO_CACHE_HEADERS)
    return Response(status_code=200, headers=NO_CACHE_HEADERS)


@router.get("/s/{token}", response_class=HTMLResponse)
def get_share(request: Request, token: str) -> Response:
    st, meta = share_svc.inspect_share_by_token(token)
    if st != "active" or meta is None:
        return _render_gone(request, st)

    # Protect one-time links (max_views == 1) with an explicit POST gate so messenger preview bots never burn them
    if meta["max_views"] == 1:
        csrf = create_csrf_token(f"share_open:{hash_token(token)}")
        return templates.TemplateResponse(
            request,
            "share_gate.html",
            {
                "share": meta,
                "token": token,
                "csrf_token": csrf,
            },
            headers=NO_CACHE_HEADERS,
        )

    # Multi-use links: do not burn views or serve content to crawler/preview bots
    ua = request.headers.get("user-agent", "")
    if ua and BOT_UA_RE.search(ua):
        return PlainTextResponse(
            "Private document (noindex).",
            status_code=200,
            headers=NO_CACHE_HEADERS,
        )

    res_st, updated_meta, content_text = share_svc.consume_and_read_share(token)
    if res_st != "ok" or updated_meta is None:
        return _render_gone(request, res_st)

    return _render_share_document(request, updated_meta, content_text)


@router.post("/s/{token}/open", response_class=HTMLResponse)
def open_one_time_share(
    request: Request,
    token: str,
    csrf_token: str = Form(""),
) -> Response:
    scope = f"share_open:{hash_token(token)}"
    if not verify_csrf_token(csrf_token, scope, max_age=3600):
        raise HTTPException(status_code=403, detail="Недействительный токен подтверждения. Обновите страницу.")

    res_st, updated_meta, content_text = share_svc.consume_and_read_share(token)
    if res_st != "ok" or updated_meta is None:
        return _render_gone(request, res_st)

    return _render_share_document(request, updated_meta, content_text)


# ---------------------------------------------------------------------------
# Standalone Publisher REST API: /api/v1/shares
# ---------------------------------------------------------------------------

@router.post("/api/v1/shares", response_model=ShareOut, status_code=201)
async def api_create_share(request: Request) -> ShareOut:
    by_type, by_label, rl_key, key_id = _require_share_publisher(request)
    rate_limiter.check(rl_key)
    return await parse_share_request(
        request,
        created_by_type=by_type,
        created_by_label=by_label,
        created_by_key_id=key_id,
    )


@router.get("/api/v1/shares", response_model=list[ShareOut])
def api_list_shares(request: Request) -> list[ShareOut]:
    _by_type, _by_label, _rl_key, key_id = _require_share_publisher(request)
    return share_svc.list_shares(created_by_key_id=key_id, include_urls=False)


@router.delete("/api/v1/shares/{share_id}", status_code=204)
def api_revoke_share(request: Request, share_id: str) -> Response:
    _by_type, _by_label, _rl_key, key_id = _require_share_publisher(request)
    share_svc.revoke_share(share_id, owner_key_id=key_id)
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# Admin Web UI: /shares
# ---------------------------------------------------------------------------

@router.get("/shares", response_class=HTMLResponse)
def admin_shares_page(request: Request) -> Response:
    user = get_admin_user_or_none(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    base_url = _effective_base_url(request)
    return templates.TemplateResponse(
        request,
        "shares.html",
        {
            "is_admin": True,
            "admin_user": user,
            "nav_csrf": create_csrf_token("admin_nav"),
            "csrf_token": create_csrf_token("admin_shares"),
            "shares": share_svc.list_shares(include_urls=True, base_url=base_url),
            "api_keys": share_svc.list_share_api_keys(),
            "base_url": base_url,
            "new_api_key": None,
            "skill_install_prompt": None,
            "created_share": None,
            "error": None,
        },
    )


@router.post("/shares", response_class=HTMLResponse)
async def admin_create_share_submit(request: Request) -> Response:
    user = _require_admin_strict(request)
    form = await request.form()
    if not verify_csrf_token(str(form.get("csrf_token", "")), "admin_shares"):
        raise HTTPException(status_code=403, detail="Недействительный CSRF-токен.")

    base_url = _effective_base_url(request)
    settings = get_settings()
    error: str | None = None
    created_share: ShareOut | None = None

    try:
        title = str(form.get("title", "")).strip() or None
        mode = str(form.get("view_mode", "multi"))
        max_views_raw = str(form.get("max_views", "")).strip()
        ttl_minutes = int(form.get("ttl_minutes", 1440))

        one_time = mode == "one_time"
        max_views: int | None = None
        if one_time:
            max_views = 1
        elif mode == "limited":
            max_views = int(max_views_raw or "5")

        upload = form.get("file")
        pasted_text = str(form.get("content_text", ""))
        pasted_name = str(form.get("filename", "")).strip()

        if upload is not None and hasattr(upload, "read") and getattr(upload, "filename", ""):
            raw_bytes = await upload.read(settings.max_file_size_bytes + 1)
            if len(raw_bytes) > settings.max_file_size_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"Файл превышает максимальный размер {settings.max_file_size_mb} МБ.",
                )
            filename = upload.filename
        elif pasted_text.strip():
            filename = pasted_name or "document.md"
            raw_bytes = pasted_text.encode("utf-8")
        else:
            raise HTTPException(status_code=400, detail="Загрузите файл (.html/.md) или вставьте текст.")

        created_share = share_svc.create_share(
            filename=filename,
            raw_bytes=raw_bytes,
            created_by_type="admin",
            created_by_label=f"Админ ({user})",
            title=title,
            one_time=one_time,
            max_views=max_views,
            ttl_minutes=ttl_minutes,
            base_url=base_url,
        )
    except Exception as exc:
        error = exc.detail if isinstance(exc, HTTPException) else str(exc)

    return templates.TemplateResponse(
        request,
        "shares.html",
        {
            "is_admin": True,
            "admin_user": user,
            "nav_csrf": create_csrf_token("admin_nav"),
            "csrf_token": create_csrf_token("admin_shares"),
            "shares": share_svc.list_shares(include_urls=True, base_url=base_url),
            "api_keys": share_svc.list_share_api_keys(),
            "base_url": base_url,
            "new_api_key": None,
            "skill_install_prompt": None,
            "created_share": created_share,
            "error": error,
        },
        status_code=400 if error else 200,
    )


@router.post("/shares/{share_id}/revoke")
def admin_revoke_share_submit(
    request: Request,
    share_id: str,
    csrf_token: str = Form(""),
) -> Response:
    _require_admin_strict(request)
    if not verify_csrf_token(csrf_token, "admin_shares"):
        raise HTTPException(status_code=403, detail="Недействительный CSRF-токен.")
    share_svc.revoke_share(share_id)
    return RedirectResponse(url="/shares", status_code=303)


@router.post("/shares/keys", response_class=HTMLResponse)
def admin_create_share_key_submit(
    request: Request,
    name: str = Form(...),
    csrf_token: str = Form(""),
) -> Response:
    user = _require_admin_strict(request)
    if not verify_csrf_token(csrf_token, "admin_shares"):
        raise HTTPException(status_code=403, detail="Недействительный CSRF-токен.")
    base_url = _effective_base_url(request)
    new_key = share_svc.create_share_api_key(name)
    skill_prompt = prompt_svc.build_share_skill_install_prompt(
        api_key=new_key["api_key"],
        key_name=new_key["name"],
        base_url=base_url,
    )
    return templates.TemplateResponse(
        request,
        "shares.html",
        {
            "is_admin": True,
            "admin_user": user,
            "nav_csrf": create_csrf_token("admin_nav"),
            "csrf_token": create_csrf_token("admin_shares"),
            "shares": share_svc.list_shares(include_urls=True, base_url=base_url),
            "api_keys": share_svc.list_share_api_keys(),
            "base_url": base_url,
            "new_api_key": new_key,
            "skill_install_prompt": skill_prompt,
            "created_share": None,
            "error": None,
        },
    )


@router.post("/shares/keys/{key_id}/revoke")
def admin_revoke_share_key_submit(
    request: Request,
    key_id: str,
    csrf_token: str = Form(""),
) -> Response:
    _require_admin_strict(request)
    if not verify_csrf_token(csrf_token, "admin_shares"):
        raise HTTPException(status_code=403, detail="Недействительный CSRF-токен.")
    share_svc.revoke_share_api_key(key_id)
    return RedirectResponse(url="/shares", status_code=303)
