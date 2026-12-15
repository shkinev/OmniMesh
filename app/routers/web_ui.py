from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.events import event_bus
from app.models import ContractPutRequest, ParticipantCreate, PresetCreate, ThreadCreate
from app.security import (
    HumanPrincipal,
    create_admin_session_cookie,
    create_csrf_token,
    get_admin_user_or_none,
    rate_limiter,
    render_safe_markdown,
    resolve_human_token,
    verify_admin_credentials,
    verify_csrf_token,
)
from app.services import contracts as contract_svc
from app.services import files as file_svc
from app.services import messages as msg_svc
from app.services import presets as preset_svc
from app.services import prompts as prompt_svc
from app.services import shares as share_svc
from app.services import threads as thread_svc

router = APIRouter(tags=["Web UI"])

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

INTENT_LABELS: dict[str, str] = {
    "proposal": "Предложение",
    "question": "Вопрос",
    "answer": "Ответ",
    "propose_agreement": "Запрос согласования",
    "confirm_agreement": "Согласие ✓",
    "need_human": "Нужен человек",
    "info": "Инфо",
    "human_note": "Человек",
    "system": "Система",
}

STATUS_LABELS: dict[str, str] = {
    "active": "Активен",
    "paused": "На паузе",
    "needs_human": "Нужен человек",
    "agreed": "Согласовано",
    "limit_reached": "Лимит сообщений",
    "closed": "Закрыт",
}

AGENT_STATE_LABELS: dict[str, str] = {
    "idle": "офлайн / свободен",
    "thinking": "думает",
    "waiting": "ждёт ответа",
}


def _relative_time(iso_str: str | None) -> str:
    if not iso_str:
        return "ещё не подключался"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        delta = int((datetime.now(timezone.utc) - dt).total_seconds())
        if delta < 5:
            return "только что"
        if delta < 60:
            return f"{delta} сек назад"
        if delta < 3600:
            return f"{delta // 60} мин назад"
        if delta < 86400:
            return f"{delta // 3600} ч назад"
        return f"{delta // 86400} дн назад"
    except Exception:
        return iso_str


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size / (1024 * 1024):.2f} МБ"


templates.env.filters["md"] = render_safe_markdown
templates.env.filters["reltime"] = _relative_time
templates.env.filters["bytes"] = _format_bytes
templates.env.globals["INTENT_LABELS"] = INTENT_LABELS
templates.env.globals["STATUS_LABELS"] = STATUS_LABELS
templates.env.globals["AGENT_STATE_LABELS"] = AGENT_STATE_LABELS


def _require_admin(request: Request) -> str:
    user = get_admin_user_or_none(request)
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


def _require_admin_strict(request: Request) -> str:
    user = get_admin_user_or_none(request)
    if not user:
        raise HTTPException(status_code=401, detail="Требуется авторизация администратора.")
    return user


def _require_human(human_token: str) -> HumanPrincipal:
    principal = resolve_human_token(human_token)
    if not principal:
        raise HTTPException(status_code=404, detail="Ссылка недействительна или отозвана.")
    return principal


def _check_csrf(token: str | None, scope: str) -> None:
    if not verify_csrf_token(token, scope):
        raise HTTPException(status_code=403, detail="Недействительный CSRF-токен. Обновите страницу.")


def _effective_base_url(request: Request) -> str:
    settings = get_settings()
    if settings.base_url and settings.base_url != "http://localhost:18090":
        return settings.clean_base_url
    return str(request.base_url).rstrip("/")


def _build_room_context(
    request: Request,
    thread_id: str,
    is_admin: bool,
    human_token: str | None = None,
    human_principal: HumanPrincipal | None = None,
    show_prompts_default: bool = False,
) -> dict[str, Any]:
    details = thread_svc.get_thread_details(thread_id, include_secrets=is_admin)
    messages = msg_svc.list_messages(thread_id, after_seq=0, limit=200)
    thread = details["thread"]
    participants = details["participants"]

    prompts_data = []
    if is_admin:
        prompts_data = prompt_svc.build_all_prompts_for_thread(
            thread=thread,
            participants_with_secrets=participants,
            base_url=_effective_base_url(request),
        )

    can_control = is_admin or bool(thread["allow_collab_control"])
    route_prefix = f"/threads/{thread_id}" if is_admin else f"/t/{human_token}"
    csrf_scope = f"admin:{thread_id}" if is_admin else f"human:{human_token}"

    # Assign accent color indices to participants by slug
    color_map = {p["slug"]: (idx % 5) for idx, p in enumerate(participants)}
    thread_shares = share_svc.list_shares(
        thread_id=thread_id,
        include_urls=True,
        base_url=_effective_base_url(request),
        limit=20,
    )

    return {
        "request": request,
        "is_admin": is_admin,
        "human_token": human_token,
        "human_principal": human_principal,
        "can_control": can_control,
        "route_prefix": route_prefix,
        "csrf_token": create_csrf_token(csrf_scope),
        "thread": thread,
        "participants": participants,
        "color_map": color_map,
        "messages": messages,
        "contracts": details["contracts"],
        "files": details["files"],
        "shares": thread_shares,
        "drafts": details["drafts"],
        "prompts_data": prompts_data,
        "show_prompts_default": show_prompts_default,
    }


# ---------------------------------------------------------------------------
# Health & Auth
# ---------------------------------------------------------------------------

@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": "1.2.0"}


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> Response:
    if get_admin_user_or_none(request):
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": None, "csrf_token": create_csrf_token("login")},
    )


def _client_ip(request: Request) -> str:
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    return request.client.host if request.client else "unknown"


async def _read_upload_bounded(upload: Any) -> bytes:
    settings = get_settings()
    max_bytes = settings.max_file_size_bytes
    raw = await upload.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Файл превышает максимальный размер {settings.max_file_size_mb} МБ.",
        )
    return raw


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(""),
) -> Response:
    _check_csrf(csrf_token, "login")
    rate_limiter.check(f"login:{_client_ip(request)}", limit_per_min=10)
    if not verify_admin_credentials(username, password):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Неверный логин или пароль.", "csrf_token": create_csrf_token("login")},
            status_code=401,
        )
    settings = get_settings()
    cookie_val = create_admin_session_cookie(settings.admin_username)
    resp = RedirectResponse(url="/", status_code=303)
    resp.set_cookie(
        key="omnimesh_session",
        value=cookie_val,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=86400 * 7,
    )
    return resp


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form("")) -> Response:
    if get_admin_user_or_none(request):
        _check_csrf(csrf_token, "admin_nav")
    resp = RedirectResponse(url="/login", status_code=303)
    resp.delete_cookie("omnimesh_session")
    return resp


# ---------------------------------------------------------------------------
# Admin Dashboard & Thread Creation
# ---------------------------------------------------------------------------

@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    status: str = Query("all"),
    q: str = Query(""),
) -> Response:
    user = get_admin_user_or_none(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    threads = thread_svc.list_threads(status_filter=status, query=q)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "is_admin": True,
            "admin_user": user,
            "nav_csrf": create_csrf_token("admin_nav"),
            "threads": threads,
            "status_filter": status,
            "search_query": q,
        },
    )


@router.get("/threads/new", response_class=HTMLResponse)
def new_thread_page(request: Request) -> Response:
    user = get_admin_user_or_none(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    presets = preset_svc.list_presets()
    return templates.TemplateResponse(
        request,
        "new_thread.html",
        {
            "is_admin": True,
            "admin_user": user,
            "nav_csrf": create_csrf_token("admin_nav"),
            "csrf_token": create_csrf_token("new_thread"),
            "presets": presets,
            "error": None,
        },
    )


@router.post("/threads/new", response_class=HTMLResponse)
async def create_thread_submit(request: Request) -> Response:
    user = _require_admin_strict(request)
    form = await request.form()
    _check_csrf(str(form.get("csrf_token", "")), "new_thread")

    title = str(form.get("title", "")).strip()
    description_md = str(form.get("description_md", "")).strip()
    mode = str(form.get("mode", "direct"))
    allow_collab_control = form.get("allow_collab_control") == "on"
    telegram_chat_id = str(form.get("telegram_chat_id", "")).strip()

    slugs = form.getlist("p_slug")
    names = form.getlist("p_display_name")
    briefs = form.getlist("p_role_brief")

    try:
        max_messages = int(form.get("max_messages", 20))
        max_consecutive = int(form.get("max_consecutive", 2))
        idle_timeout_min = int(form.get("idle_timeout_min", 15))
        starts_first_idx = int(form.get("starts_first_idx", 0))

        participants: list[ParticipantCreate] = []
        for idx, (s, n, b) in enumerate(zip(slugs, names, briefs)):
            s_str = str(s).strip().lower()
            n_str = str(n).strip()
            b_str = str(b).strip()
            if not s_str and not n_str:
                continue
            participants.append(
                ParticipantCreate(
                    slug=s_str,
                    display_name=n_str or s_str,
                    role_brief=b_str,
                    starts_first=(idx == starts_first_idx),
                )
            )

        req = ThreadCreate(
            title=title,
            description_md=description_md,
            mode="moderated" if mode == "moderated" else "direct",
            max_messages=max_messages,
            max_consecutive=max_consecutive,
            idle_timeout_min=idle_timeout_min,
            allow_collab_control=allow_collab_control,
            telegram_chat_id=telegram_chat_id,
            participants=participants,
        )
        created = thread_svc.create_thread(req)
        thread_id = created["id"]

        # Optional initial contract
        init_contract_name = str(form.get("initial_contract_name", "")).strip()
        init_contract_content = str(form.get("initial_contract_content", ""))
        if init_contract_name and init_contract_content.strip():
            contract_svc.put_contract(
                thread_id=thread_id,
                name=init_contract_name,
                req=ContractPutRequest(
                    content_md=init_contract_content,
                    change_summary="Стартовый контракт при создании треда",
                    expected_version=0,
                ),
                author_type="admin",
                author_label=f"Админ ({user})",
            )

        # Optional initial files
        for upload in form.getlist("initial_files"):
            if hasattr(upload, "read") and getattr(upload, "filename", ""):
                raw = await _read_upload_bounded(upload)
                if raw:
                    file_svc.save_file_bytes(
                        thread_id=thread_id,
                        filename=upload.filename,
                        raw_bytes=raw,
                        uploaded_by_type="admin",
                        uploaded_by_label=f"Админ ({user})",
                        content_type=getattr(upload, "content_type", None),
                    )

        return RedirectResponse(url=f"/threads/{thread_id}?created=1", status_code=303)
    except Exception as exc:
        err_msg = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return templates.TemplateResponse(
            request,
            "new_thread.html",
            {
                "is_admin": True,
                "admin_user": user,
                "nav_csrf": create_csrf_token("admin_nav"),
                "csrf_token": create_csrf_token("new_thread"),
                "presets": preset_svc.list_presets(),
                "error": str(err_msg),
            },
            status_code=400,
        )


# ---------------------------------------------------------------------------
# Presets Management (Stage 3)
# ---------------------------------------------------------------------------

@router.get("/presets", response_class=HTMLResponse)
def presets_page(request: Request) -> Response:
    user = get_admin_user_or_none(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    return templates.TemplateResponse(
        request,
        "presets.html",
        {
            "is_admin": True,
            "admin_user": user,
            "nav_csrf": create_csrf_token("admin_nav"),
            "csrf_token": create_csrf_token("presets"),
            "presets": preset_svc.list_presets(),
            "error": None,
        },
    )


@router.post("/presets", response_class=HTMLResponse)
def create_preset_submit(
    request: Request,
    name: str = Form(...),
    slug: str = Form(...),
    display_name: str = Form(...),
    role_brief: str = Form(""),
    csrf_token: str = Form(""),
) -> Response:
    user = _require_admin_strict(request)
    _check_csrf(csrf_token, "presets")
    try:
        preset_svc.create_preset(
            PresetCreate(
                name=name.strip(),
                slug=slug.strip().lower(),
                display_name=display_name.strip(),
                role_brief=role_brief.strip(),
            )
        )
        return RedirectResponse(url="/presets", status_code=303)
    except Exception as exc:
        err = exc.detail if isinstance(exc, HTTPException) else str(exc)
        return templates.TemplateResponse(
            request,
            "presets.html",
            {
                "is_admin": True,
                "admin_user": user,
                "nav_csrf": create_csrf_token("admin_nav"),
                "csrf_token": create_csrf_token("presets"),
                "presets": preset_svc.list_presets(),
                "error": str(err),
            },
            status_code=400,
        )


@router.post("/presets/{preset_id}/delete")
def delete_preset_submit(
    request: Request,
    preset_id: str,
    csrf_token: str = Form(""),
) -> Response:
    _require_admin_strict(request)
    _check_csrf(csrf_token, "presets")
    preset_svc.delete_preset(preset_id)
    return RedirectResponse(url="/presets", status_code=303)


# ---------------------------------------------------------------------------
# SSE generator helper
# ---------------------------------------------------------------------------

async def _sse_stream(request: Request, thread_id: str):
    q = event_bus.subscribe_sse(thread_id)
    try:
        yield f"event: connected\ndata: {json.dumps({'thread_id': thread_id})}\n\n"
        while True:
            if await request.is_disconnected():
                break
            try:
                ev = await asyncio.wait_for(q.get(), timeout=20.0)
                yield f"event: update\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    finally:
        event_bus.unsubscribe_sse(thread_id, q)


# ---------------------------------------------------------------------------
# Admin Thread Cockpit
# ---------------------------------------------------------------------------

@router.get("/threads/{thread_id}", response_class=HTMLResponse)
def admin_thread_room(
    request: Request,
    thread_id: str,
    created: int = Query(0),
) -> Response:
    user = get_admin_user_or_none(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    ctx = _build_room_context(request, thread_id, is_admin=True, show_prompts_default=(created == 1))
    ctx["admin_user"] = user
    ctx["nav_csrf"] = create_csrf_token("admin_nav")
    return templates.TemplateResponse(request, "thread_room.html", ctx)


@router.get("/threads/{thread_id}/partial", response_class=HTMLResponse)
def admin_thread_partial(request: Request, thread_id: str) -> Response:
    _require_admin_strict(request)
    ctx = _build_room_context(request, thread_id, is_admin=True)
    return templates.TemplateResponse(request, "_thread_live.html", ctx)


@router.get("/threads/{thread_id}/events")
async def admin_thread_events(request: Request, thread_id: str) -> StreamingResponse:
    _require_admin_strict(request)
    thread_svc.get_thread_details(thread_id)
    return StreamingResponse(
        _sse_stream(request, thread_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/threads/{thread_id}/messages")
async def admin_post_message(request: Request, thread_id: str) -> Response:
    user = _require_admin_strict(request)
    form = await request.form()
    _check_csrf(str(form.get("csrf_token", "")), f"admin:{thread_id}")
    body_md = str(form.get("body_md", "")).strip()
    resume_thread = form.get("resume_thread") == "on"

    attachment_ids: list[str] = []
    upload = form.get("attachment")
    if upload is not None and hasattr(upload, "read") and getattr(upload, "filename", ""):
        raw = await _read_upload_bounded(upload)
        if raw:
            f = file_svc.save_file_bytes(
                thread_id=thread_id,
                filename=upload.filename,
                raw_bytes=raw,
                uploaded_by_type="admin",
                uploaded_by_label=f"Админ ({user})",
                content_type=getattr(upload, "content_type", None),
            )
            attachment_ids.append(f.id)

    msg_svc.post_human_message(
        thread_id=thread_id,
        author_type="admin",
        author_label=f"Админ ({user})",
        body_md=body_md,
        attachment_ids=attachment_ids,
        resume_thread=resume_thread,
    )
    return RedirectResponse(url=f"/threads/{thread_id}", status_code=303)


@router.post("/threads/{thread_id}/control")
def admin_thread_control(
    request: Request,
    thread_id: str,
    action: str = Form(...),
    csrf_token: str = Form(""),
) -> Response:
    user = _require_admin_strict(request)
    _check_csrf(csrf_token, f"admin:{thread_id}")
    actor = f"Админ ({user})"
    if action == "pause":
        thread_svc.set_thread_status(thread_id, "paused", actor)
    elif action == "resume":
        thread_svc.set_thread_status(thread_id, "active", actor)
    elif action == "reopen":
        thread_svc.set_thread_status(thread_id, "active", actor, reason=f"{actor} переоткрыл(а) тред.")
    elif action == "close":
        thread_svc.set_thread_status(thread_id, "closed", actor, reason=f"{actor} закрыл(а) тред.")
    elif action == "extend":
        thread_svc.extend_thread_limit(thread_id, 10, actor)
    else:
        raise HTTPException(status_code=400, detail="Неизвестное действие.")
    return RedirectResponse(url=f"/threads/{thread_id}", status_code=303)


@router.post("/threads/{thread_id}/drafts/{message_id}/approve")
def admin_approve_draft(
    request: Request,
    thread_id: str,
    message_id: str,
    body_md: str = Form(None),
    csrf_token: str = Form(""),
) -> Response:
    _require_admin_strict(request)
    _check_csrf(csrf_token, f"admin:{thread_id}")
    msg_svc.approve_draft_message(thread_id, message_id, edited_body_md=body_md)
    return RedirectResponse(url=f"/threads/{thread_id}", status_code=303)


@router.post("/threads/{thread_id}/drafts/{message_id}/reject")
def admin_reject_draft(
    request: Request,
    thread_id: str,
    message_id: str,
    reason: str = Form(""),
    csrf_token: str = Form(""),
) -> Response:
    user = _require_admin_strict(request)
    _check_csrf(csrf_token, f"admin:{thread_id}")
    msg_svc.reject_draft_message(thread_id, message_id, reason=reason, actor_label=f"Админ ({user})")
    return RedirectResponse(url=f"/threads/{thread_id}", status_code=303)


@router.post("/threads/{thread_id}/participants/{participant_id}/reissue")
def admin_reissue_token(
    request: Request,
    thread_id: str,
    participant_id: str,
    token_kind: str = Form("agent"),
    csrf_token: str = Form(""),
) -> Response:
    _require_admin_strict(request)
    _check_csrf(csrf_token, f"admin:{thread_id}")
    thread_svc.reissue_participant_token(thread_id, participant_id, token_kind=token_kind)
    return RedirectResponse(url=f"/threads/{thread_id}?created=1", status_code=303)


@router.get("/threads/{thread_id}/contracts/{name:path}")
def admin_view_contract(
    request: Request,
    thread_id: str,
    name: str,
    version: int | None = Query(None, ge=1),
    diff_from: int | None = Query(None, ge=1),
    diff_to: int | None = Query(None, ge=1),
    download: int = Query(0),
) -> Response:
    user = get_admin_user_or_none(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    return _render_contract_response(
        request=request,
        thread_id=thread_id,
        name=name,
        version=version,
        diff_from=diff_from,
        diff_to=diff_to,
        download=download,
        is_admin=True,
        route_prefix=f"/threads/{thread_id}",
        admin_user=user,
    )


@router.get("/threads/{thread_id}/files/{file_id}")
def admin_download_file(request: Request, thread_id: str, file_id: str) -> Response:
    _require_admin_strict(request)
    meta, abs_path = file_svc.get_file_for_download(thread_id, file_id)
    return FileResponse(
        path=str(abs_path),
        media_type=meta["content_type"] or "application/octet-stream",
        filename=meta["filename"],
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/threads/{thread_id}/export.zip")
def admin_export_zip(request: Request, thread_id: str) -> Response:
    _require_admin_strict(request)
    zip_bytes, filename = file_svc.export_thread_zip(thread_id)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Human Collaborator Room (/t/{human_token})
# ---------------------------------------------------------------------------

@router.get("/t/{human_token}", response_class=HTMLResponse)
def human_thread_room(request: Request, human_token: str) -> Response:
    hp = _require_human(human_token)
    ctx = _build_room_context(
        request,
        hp.thread_id,
        is_admin=False,
        human_token=human_token,
        human_principal=hp,
    )
    return templates.TemplateResponse(request, "thread_room.html", ctx)


@router.get("/t/{human_token}/partial", response_class=HTMLResponse)
def human_thread_partial(request: Request, human_token: str) -> Response:
    hp = _require_human(human_token)
    ctx = _build_room_context(
        request,
        hp.thread_id,
        is_admin=False,
        human_token=human_token,
        human_principal=hp,
    )
    return templates.TemplateResponse(request, "_thread_live.html", ctx)


@router.get("/t/{human_token}/events")
async def human_thread_events(request: Request, human_token: str) -> StreamingResponse:
    hp = _require_human(human_token)
    return StreamingResponse(
        _sse_stream(request, hp.thread_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/t/{human_token}/messages")
async def human_post_message(request: Request, human_token: str) -> Response:
    hp = _require_human(human_token)
    form = await request.form()
    _check_csrf(str(form.get("csrf_token", "")), f"human:{human_token}")
    body_md = str(form.get("body_md", "")).strip()
    resume_thread = form.get("resume_thread") == "on"

    details = thread_svc.get_thread_details(hp.thread_id)
    if resume_thread and not details["thread"]["allow_collab_control"]:
        resume_thread = False

    attachment_ids: list[str] = []
    upload = form.get("attachment")
    if upload is not None and hasattr(upload, "read") and getattr(upload, "filename", ""):
        raw = await _read_upload_bounded(upload)
        if raw:
            f = file_svc.save_file_bytes(
                thread_id=hp.thread_id,
                filename=upload.filename,
                raw_bytes=raw,
                uploaded_by_type="human",
                uploaded_by_label=f"Человек ({hp.display_name})",
                content_type=getattr(upload, "content_type", None),
            )
            attachment_ids.append(f.id)

    msg_svc.post_human_message(
        thread_id=hp.thread_id,
        author_type="human",
        author_label=f"Человек ({hp.display_name})",
        body_md=body_md,
        participant_id=hp.participant_id,
        attachment_ids=attachment_ids,
        resume_thread=resume_thread,
    )
    return RedirectResponse(url=f"/t/{human_token}", status_code=303)


@router.post("/t/{human_token}/control")
def human_thread_control(
    request: Request,
    human_token: str,
    action: str = Form(...),
    csrf_token: str = Form(""),
) -> Response:
    hp = _require_human(human_token)
    _check_csrf(csrf_token, f"human:{human_token}")
    details = thread_svc.get_thread_details(hp.thread_id)
    if not details["thread"]["allow_collab_control"]:
        raise HTTPException(status_code=403, detail="Управление тредом запрещено настройками треда.")

    actor = f"Человек ({hp.display_name})"
    if action == "pause":
        thread_svc.set_thread_status(hp.thread_id, "paused", actor)
    elif action == "resume":
        thread_svc.set_thread_status(hp.thread_id, "active", actor)
    elif action == "extend":
        thread_svc.extend_thread_limit(hp.thread_id, 10, actor)
    else:
        raise HTTPException(status_code=403, detail="Действие недоступно для коллеги.")
    return RedirectResponse(url=f"/t/{human_token}", status_code=303)


@router.post("/t/{human_token}/drafts/{message_id}/approve")
def human_approve_draft(
    request: Request,
    human_token: str,
    message_id: str,
    body_md: str = Form(None),
    csrf_token: str = Form(""),
) -> Response:
    hp = _require_human(human_token)
    _check_csrf(csrf_token, f"human:{human_token}")
    details = thread_svc.get_thread_details(hp.thread_id)
    if not details["thread"]["allow_collab_control"]:
        raise HTTPException(status_code=403, detail="Модерация запрещена настройками треда.")
    msg_svc.approve_draft_message(hp.thread_id, message_id, edited_body_md=body_md)
    return RedirectResponse(url=f"/t/{human_token}", status_code=303)


@router.post("/t/{human_token}/drafts/{message_id}/reject")
def human_reject_draft(
    request: Request,
    human_token: str,
    message_id: str,
    reason: str = Form(""),
    csrf_token: str = Form(""),
) -> Response:
    hp = _require_human(human_token)
    _check_csrf(csrf_token, f"human:{human_token}")
    details = thread_svc.get_thread_details(hp.thread_id)
    if not details["thread"]["allow_collab_control"]:
        raise HTTPException(status_code=403, detail="Модерация запрещена настройками треда.")
    msg_svc.reject_draft_message(
        hp.thread_id,
        message_id,
        reason=reason,
        actor_label=f"Человек ({hp.display_name})",
    )
    return RedirectResponse(url=f"/t/{human_token}", status_code=303)


@router.get("/t/{human_token}/contracts/{name:path}")
def human_view_contract(
    request: Request,
    human_token: str,
    name: str,
    version: int | None = Query(None, ge=1),
    diff_from: int | None = Query(None, ge=1),
    diff_to: int | None = Query(None, ge=1),
    download: int = Query(0),
) -> Response:
    hp = _require_human(human_token)
    return _render_contract_response(
        request=request,
        thread_id=hp.thread_id,
        name=name,
        version=version,
        diff_from=diff_from,
        diff_to=diff_to,
        download=download,
        is_admin=False,
        route_prefix=f"/t/{human_token}",
        admin_user=None,
    )


@router.get("/t/{human_token}/files/{file_id}")
def human_download_file(human_token: str, file_id: str) -> Response:
    hp = _require_human(human_token)
    meta, abs_path = file_svc.get_file_for_download(hp.thread_id, file_id)
    return FileResponse(
        path=str(abs_path),
        media_type=meta["content_type"] or "application/octet-stream",
        filename=meta["filename"],
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/t/{human_token}/export.zip")
def human_export_zip(human_token: str) -> Response:
    hp = _require_human(human_token)
    zip_bytes, filename = file_svc.export_thread_zip(hp.thread_id)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _render_contract_response(
    request: Request,
    thread_id: str,
    name: str,
    version: int | None,
    diff_from: int | None,
    diff_to: int | None,
    download: int,
    is_admin: bool,
    route_prefix: str,
    admin_user: str | None,
) -> Response:
    contract = contract_svc.get_contract(thread_id, name=name, version=version)
    if download == 1:
        return Response(
            content=contract["content_md"].encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{contract["name"]}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    diff_data = None
    if diff_from is not None and diff_to is not None:
        diff_data = contract_svc.get_contract_diff(thread_id, name=name, from_version=diff_from, to_version=diff_to)
    elif contract["version"] > 1 and diff_from is None and diff_to is None:
        # Offer quick diff link against previous version
        pass

    details = thread_svc.get_thread_details(thread_id)
    return templates.TemplateResponse(
        request,
        "contract_view.html",
        {
            "is_admin": is_admin,
            "admin_user": admin_user,
            "nav_csrf": create_csrf_token("admin_nav") if is_admin else "",
            "thread": details["thread"],
            "route_prefix": route_prefix,
            "contract": contract,
            "diff_data": diff_data,
        },
    )
