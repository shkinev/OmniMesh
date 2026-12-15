from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse

from app.events import event_bus
from app.models import (
    ContractPutRequest,
    FileSummary,
    FileUploadJsonRequest,
    HeartbeatRequest,
    MessageCreateRequest,
    MessageOut,
    ShareOut,
    ThreadStateResponse,
    WaitResponse,
)
from app.security import (
    AgentPrincipal,
    get_current_agent,
    get_current_agent_for_thread,
    rate_limiter,
)
from app.services import contracts as contract_svc
from app.services import files as file_svc
from app.services import messages as msg_svc
from app.services import shares as share_svc
from app.services import threads as thread_svc

router = APIRouter(prefix="/api/v1", tags=["Agent API v1"])


# ---------------------------------------------------------------------------
# Shared handler logic (used by both /thread/* and /threads/{thread_id}/*)
# ---------------------------------------------------------------------------

async def _handle_wait(agent: AgentPrincipal, after_seq: int, timeout: int) -> WaitResponse:
    seen_rev = event_bus.current_rev(agent.thread_id)
    state = thread_svc.build_agent_state(agent.thread_id, agent.participant_id, touch_presence=False)

    if state.thread.last_seq > after_seq or state.thread.status != "active":
        new_msgs = msg_svc.list_messages(
            agent.thread_id,
            after_seq=after_seq,
            limit=100,
            reader_participant_id=agent.participant_id,
        )
        # Re-read state so last_read_seq/presence is fresh
        thread_svc.update_participant_presence(
            agent.thread_id,
            agent.participant_id,
            agent_state="thinking" if state.next_action == "reply_now" else "idle",
        )
        state = thread_svc.build_agent_state(agent.thread_id, agent.participant_id, touch_presence=False)
        return WaitResponse(changed=True, timed_out=False, state=state, new_messages=new_msgs)

    # Mark agent as waiting before sleeping (does not wake other /wait listeners)
    thread_svc.update_participant_presence(agent.thread_id, agent.participant_id, agent_state="waiting")

    woke = await event_bus.wait_for_change(agent.thread_id, seen_rev=seen_rev, timeout=float(timeout))

    new_msgs = msg_svc.list_messages(
        agent.thread_id,
        after_seq=after_seq,
        limit=100,
        reader_participant_id=agent.participant_id,
    )
    state = thread_svc.build_agent_state(agent.thread_id, agent.participant_id, touch_presence=False)
    changed = woke or bool(new_msgs) or state.thread.status != "active"
    next_presence = "thinking" if (changed and state.next_action == "reply_now") else "waiting"
    if state.next_action.startswith("stop_"):
        next_presence = "idle"
    thread_svc.update_participant_presence(agent.thread_id, agent.participant_id, agent_state=next_presence)
    state = thread_svc.build_agent_state(agent.thread_id, agent.participant_id, touch_presence=False)

    return WaitResponse(
        changed=changed,
        timed_out=not changed,
        state=state,
        new_messages=new_msgs,
    )


async def _handle_upload_file(request: Request, agent: AgentPrincipal) -> FileSummary:
    rate_limiter.check(f"file:{agent.token_hash}")
    ct = (request.headers.get("content-type") or "").lower()

    if "multipart/form-data" in ct:
        from app.config import get_settings

        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise HTTPException(status_code=400, detail="Поле 'file' обязательно для multipart/form-data.")
        filename = getattr(upload, "filename", None) or "upload.bin"
        max_bytes = get_settings().max_file_size_bytes
        raw_bytes = await upload.read(max_bytes + 1)
        if len(raw_bytes) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Файл превышает максимальный размер {get_settings().max_file_size_mb} МБ.",
            )
        file_ct = getattr(upload, "content_type", None)
        return file_svc.save_file_bytes(
            thread_id=agent.thread_id,
            filename=filename,
            raw_bytes=raw_bytes,
            uploaded_by_type="agent",
            uploaded_by_label=agent.display_name,
            content_type=file_ct,
        )

    # JSON upload
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Ожидался JSON или multipart/form-data.")

    req = FileUploadJsonRequest.model_validate(body)
    raw_bytes = file_svc.decode_json_file_payload(req.content_text, req.content_base64)
    return file_svc.save_file_bytes(
        thread_id=agent.thread_id,
        filename=req.filename,
        raw_bytes=raw_bytes,
        uploaded_by_type="agent",
        uploaded_by_label=agent.display_name,
        content_type=req.content_type,
    )


def _handle_download_file(agent: AgentPrincipal, file_id: str) -> FileResponse:
    meta, abs_path = file_svc.get_file_for_download(agent.thread_id, file_id)
    return FileResponse(
        path=str(abs_path),
        media_type=meta["content_type"] or "application/octet-stream",
        filename=meta["filename"],
        content_disposition_type="attachment",
        headers={"X-Content-Type-Options": "nosniff"},
    )


def _handle_post_message(agent: AgentPrincipal, req: MessageCreateRequest, response: Response) -> MessageOut:
    rate_limiter.check(f"msg:{agent.token_hash}")
    msg, created = msg_svc.post_agent_message(
        thread_id=agent.thread_id,
        participant_id=agent.participant_id,
        author_label=agent.display_name,
        req=req,
    )
    response.status_code = 201 if created else 200
    return msg


def _handle_put_contract(agent: AgentPrincipal, name: str, req: ContractPutRequest) -> dict[str, Any]:
    rate_limiter.check(f"contract:{agent.token_hash}")
    return contract_svc.put_contract(
        thread_id=agent.thread_id,
        name=name,
        req=req,
        author_type="agent",
        author_label=agent.display_name,
        participant_id=agent.participant_id,
    )


# ---------------------------------------------------------------------------
# Alias routes: /api/v1/thread/...
# ---------------------------------------------------------------------------

@router.get("/thread/state", response_model=ThreadStateResponse)
def get_my_thread_state(agent: AgentPrincipal = Depends(get_current_agent)) -> ThreadStateResponse:
    return thread_svc.build_agent_state(agent.thread_id, agent.participant_id)


@router.get("/thread/messages", response_model=list[MessageOut])
def get_my_thread_messages(
    after_seq: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    agent: AgentPrincipal = Depends(get_current_agent),
) -> list[MessageOut]:
    return msg_svc.list_messages(
        agent.thread_id,
        after_seq=after_seq,
        limit=limit,
        reader_participant_id=agent.participant_id,
    )


@router.get("/thread/wait", response_model=WaitResponse)
async def wait_my_thread(
    after_seq: int = Query(0, ge=0),
    timeout: int = Query(45, ge=1, le=55),
    agent: AgentPrincipal = Depends(get_current_agent),
) -> WaitResponse:
    return await _handle_wait(agent, after_seq=after_seq, timeout=timeout)


@router.post("/thread/messages", response_model=MessageOut)
def post_my_thread_message(
    req: MessageCreateRequest,
    response: Response,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> MessageOut:
    return _handle_post_message(agent, req, response)


@router.post("/thread/heartbeat")
def post_my_heartbeat(
    req: HeartbeatRequest,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> dict[str, str]:
    thread_svc.update_participant_presence(agent.thread_id, agent.participant_id, agent_state=req.agent_state)
    return {"status": "ok", "agent_state": req.agent_state}


@router.get("/thread/contracts")
def list_my_contracts(agent: AgentPrincipal = Depends(get_current_agent)) -> list[dict[str, Any]]:
    return contract_svc.list_contracts(agent.thread_id)


@router.get("/thread/contracts/{name:path}")
def get_my_contract(
    name: str,
    version: int | None = Query(None, ge=1),
    agent: AgentPrincipal = Depends(get_current_agent),
) -> dict[str, Any]:
    return contract_svc.get_contract(agent.thread_id, name=name, version=version)


@router.put("/thread/contracts/{name:path}")
def put_my_contract(
    name: str,
    req: ContractPutRequest,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> dict[str, Any]:
    return _handle_put_contract(agent, name, req)


@router.post("/thread/files", response_model=FileSummary, status_code=201)
async def upload_my_file(
    request: Request,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> FileSummary:
    return await _handle_upload_file(request, agent)


@router.get("/thread/files/{file_id}")
def download_my_file(
    file_id: str,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> FileResponse:
    return _handle_download_file(agent, file_id)


@router.post("/thread/shares", response_model=ShareOut, status_code=201)
async def create_my_thread_share(
    request: Request,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> ShareOut:
    from app.routers.shares import parse_share_request

    rate_limiter.check(f"share:{agent.token_hash}")
    return await parse_share_request(
        request,
        created_by_type="agent",
        created_by_label=agent.display_name,
        thread_id=agent.thread_id,
    )


@router.get("/thread/shares", response_model=list[ShareOut])
def list_my_thread_shares(
    agent: AgentPrincipal = Depends(get_current_agent),
) -> list[ShareOut]:
    return share_svc.list_shares(thread_id=agent.thread_id, include_urls=False)


# ---------------------------------------------------------------------------
# Explicit thread_id routes: /api/v1/threads/{thread_id}/...
# ---------------------------------------------------------------------------

@router.get("/threads/{thread_id}/state", response_model=ThreadStateResponse)
def get_thread_state(
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> ThreadStateResponse:
    return thread_svc.build_agent_state(agent.thread_id, agent.participant_id)


@router.get("/threads/{thread_id}/messages", response_model=list[MessageOut])
def get_thread_messages(
    after_seq: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> list[MessageOut]:
    return msg_svc.list_messages(
        agent.thread_id,
        after_seq=after_seq,
        limit=limit,
        reader_participant_id=agent.participant_id,
    )


@router.get("/threads/{thread_id}/wait", response_model=WaitResponse)
async def wait_thread(
    after_seq: int = Query(0, ge=0),
    timeout: int = Query(45, ge=1, le=55),
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> WaitResponse:
    return await _handle_wait(agent, after_seq=after_seq, timeout=timeout)


@router.post("/threads/{thread_id}/messages", response_model=MessageOut)
def post_thread_message(
    req: MessageCreateRequest,
    response: Response,
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> MessageOut:
    return _handle_post_message(agent, req, response)


@router.post("/threads/{thread_id}/heartbeat")
def post_thread_heartbeat(
    req: HeartbeatRequest,
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> dict[str, str]:
    thread_svc.update_participant_presence(agent.thread_id, agent.participant_id, agent_state=req.agent_state)
    return {"status": "ok", "agent_state": req.agent_state}


@router.get("/threads/{thread_id}/contracts")
def list_thread_contracts(
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> list[dict[str, Any]]:
    return contract_svc.list_contracts(agent.thread_id)


@router.get("/threads/{thread_id}/contracts/{name:path}")
def get_thread_contract(
    name: str,
    version: int | None = Query(None, ge=1),
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> dict[str, Any]:
    return contract_svc.get_contract(agent.thread_id, name=name, version=version)


@router.put("/threads/{thread_id}/contracts/{name:path}")
def put_thread_contract(
    name: str,
    req: ContractPutRequest,
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> dict[str, Any]:
    return _handle_put_contract(agent, name, req)


@router.post("/threads/{thread_id}/files", response_model=FileSummary, status_code=201)
async def upload_thread_file(
    request: Request,
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> FileSummary:
    return await _handle_upload_file(request, agent)


@router.get("/threads/{thread_id}/files/{file_id}")
def download_thread_file(
    file_id: str,
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> FileResponse:
    return _handle_download_file(agent, file_id)


@router.post("/threads/{thread_id}/shares", response_model=ShareOut, status_code=201)
async def create_thread_share(
    request: Request,
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> ShareOut:
    from app.routers.shares import parse_share_request

    rate_limiter.check(f"share:{agent.token_hash}")
    return await parse_share_request(
        request,
        created_by_type="agent",
        created_by_label=agent.display_name,
        thread_id=agent.thread_id,
    )


@router.get("/threads/{thread_id}/shares", response_model=list[ShareOut])
def list_thread_shares(
    agent: AgentPrincipal = Depends(get_current_agent_for_thread),
) -> list[ShareOut]:
    return share_svc.list_shares(thread_id=agent.thread_id, include_urls=False)
