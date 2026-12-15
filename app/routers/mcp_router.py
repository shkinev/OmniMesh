from __future__ import annotations

import base64
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app.models import ContractPutRequest, MessageCreateRequest
from app.routers.api_v1 import _handle_wait
from app.security import AgentPrincipal, get_current_agent, rate_limiter
from app.services import contracts as contract_svc
from app.services import files as file_svc
from app.services import messages as msg_svc
from app.services import shares as share_svc
from app.services import threads as thread_svc

router = APIRouter(tags=["MCP"])

MCP_PROTOCOL_VERSION = "2025-03-26"

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "mesh_get_state",
        "description": "Получить текущее состояние треда, список участников, контракты, файлы и next_action.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "mesh_read_messages",
        "description": "Прочитать опубликованные сообщения треда новее after_seq.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "after_seq": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "mesh_wait_for_reply",
        "description": "Дождаться нового сообщения, обновления контракта или смены статуса треда (long-polling).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "after_seq": {"type": "integer", "minimum": 0},
                "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 55, "default": 45},
            },
            "required": ["after_seq"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mesh_send_message",
        "description": "Отправить сообщение в тред от имени вашего агента.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "body_md": {"type": "string", "minLength": 1},
                "intent": {
                    "type": "string",
                    "enum": [
                        "proposal",
                        "question",
                        "answer",
                        "propose_agreement",
                        "confirm_agreement",
                        "need_human",
                        "info",
                    ],
                    "default": "answer",
                },
                "reply_to_seq": {"type": ["integer", "null"], "minimum": 1},
                "attachment_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
                "idempotency_key": {"type": ["string", "null"]},
            },
            "required": ["body_md"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mesh_upload_file",
        "description": "Загрузить файл-вложение в тред (текстовый через content_text или бинарный через content_base64).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "minLength": 1, "maxLength": 120},
                "content_text": {"type": ["string", "null"]},
                "content_base64": {"type": ["string", "null"]},
                "content_type": {"type": ["string", "null"]},
            },
            "required": ["filename"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mesh_download_file",
        "description": "Скачать файл треда по file_id (возвращает текст UTF-8 или base64 для бинарных файлов).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_id": {"type": "string", "minLength": 1},
            },
            "required": ["file_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mesh_get_contract",
        "description": "Прочитать закреплённый версионируемый контракт треда (по умолчанию последняя версия).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "version": {"type": ["integer", "null"], "minimum": 1},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mesh_put_contract",
        "description": "Создать или обновить закреплённый контракт с optimistic locking (expected_version=0 для нового).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "content_md": {"type": "string"},
                "expected_version": {"type": "integer", "minimum": 0},
                "change_summary": {"type": "string", "default": ""},
            },
            "required": ["name", "content_md", "expected_version"],
            "additionalProperties": False,
        },
    },
    {
        "name": "mesh_publish_share",
        "description": "Опубликовать HTML или Markdown файл и получить временную (разовую или многоразовую, noindex) ссылку для просмотра человеком.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "minLength": 1, "maxLength": 120},
                "content_text": {"type": "string", "minLength": 1},
                "title": {"type": ["string", "null"], "maxLength": 200},
                "one_time": {"type": "boolean", "default": False},
                "max_views": {"type": ["integer", "null"], "minimum": 1, "maximum": 100000},
                "ttl_minutes": {"type": "integer", "minimum": 1, "maximum": 129600, "default": 1440},
            },
            "required": ["filename", "content_text"],
            "additionalProperties": False,
        },
    },
]


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


async def _execute_tool(agent: AgentPrincipal, name: str, args: dict[str, Any]) -> Any:
    if name == "mesh_get_state":
        return thread_svc.build_agent_state(agent.thread_id, agent.participant_id).model_dump()

    if name == "mesh_read_messages":
        after_seq = int(args.get("after_seq", 0))
        limit = int(args.get("limit", 50))
        msgs = msg_svc.list_messages(
            agent.thread_id,
            after_seq=after_seq,
            limit=limit,
            reader_participant_id=agent.participant_id,
        )
        return [m.model_dump() for m in msgs]

    if name == "mesh_wait_for_reply":
        after_seq = int(args["after_seq"])
        timeout_sec = max(1, min(55, int(args.get("timeout_sec", 45))))
        res = await _handle_wait(agent, after_seq=after_seq, timeout=timeout_sec)
        return res.model_dump()

    if name == "mesh_send_message":
        rate_limiter.check(f"msg:{agent.token_hash}")
        req = MessageCreateRequest(
            body_md=args["body_md"],
            intent=args.get("intent", "answer"),
            reply_to_seq=args.get("reply_to_seq"),
            attachment_ids=args.get("attachment_ids") or [],
            idempotency_key=args.get("idempotency_key"),
        )
        msg, _created = msg_svc.post_agent_message(
            thread_id=agent.thread_id,
            participant_id=agent.participant_id,
            author_label=agent.display_name,
            req=req,
        )
        return msg.model_dump()

    if name == "mesh_upload_file":
        rate_limiter.check(f"file:{agent.token_hash}")
        raw_bytes = file_svc.decode_json_file_payload(args.get("content_text"), args.get("content_base64"))
        f = file_svc.save_file_bytes(
            thread_id=agent.thread_id,
            filename=args["filename"],
            raw_bytes=raw_bytes,
            uploaded_by_type="agent",
            uploaded_by_label=agent.display_name,
            content_type=args.get("content_type"),
        )
        return f.model_dump()

    if name == "mesh_download_file":
        meta, abs_path = file_svc.get_file_for_download(agent.thread_id, args["file_id"])
        raw = abs_path.read_bytes()
        try:
            text = raw.decode("utf-8")
            return {
                "id": meta["id"],
                "filename": meta["filename"],
                "content_type": meta["content_type"],
                "size_bytes": meta["size_bytes"],
                "sha256": meta["sha256"],
                "content_text": text,
            }
        except UnicodeDecodeError:
            return {
                "id": meta["id"],
                "filename": meta["filename"],
                "content_type": meta["content_type"],
                "size_bytes": meta["size_bytes"],
                "sha256": meta["sha256"],
                "content_base64": base64.b64encode(raw).decode("ascii"),
            }

    if name == "mesh_get_contract":
        return contract_svc.get_contract(
            agent.thread_id,
            name=args["name"],
            version=args.get("version"),
        )

    if name == "mesh_put_contract":
        rate_limiter.check(f"contract:{agent.token_hash}")
        req = ContractPutRequest(
            content_md=args["content_md"],
            expected_version=int(args["expected_version"]),
            change_summary=args.get("change_summary", ""),
        )
        return contract_svc.put_contract(
            thread_id=agent.thread_id,
            name=args["name"],
            req=req,
            author_type="agent",
            author_label=agent.display_name,
            participant_id=agent.participant_id,
        )

    if name == "mesh_publish_share":
        rate_limiter.check(f"share:{agent.token_hash}")
        content_text = str(args["content_text"])
        out = share_svc.create_share(
            filename=args["filename"],
            raw_bytes=content_text.encode("utf-8"),
            created_by_type="agent",
            created_by_label=agent.display_name,
            title=args.get("title"),
            one_time=bool(args.get("one_time", False)),
            max_views=int(args["max_views"]) if args.get("max_views") is not None else None,
            ttl_minutes=int(args.get("ttl_minutes", 1440)),
            thread_id=agent.thread_id,
        )
        return out.model_dump()

    raise HTTPException(status_code=404, detail=f"Неизвестный MCP-инструмент: {name}")


async def _handle_single_rpc(agent: AgentPrincipal, payload: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0":
        return _jsonrpc_error(None, -32600, "Invalid JSON-RPC 2.0 Request")

    req_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}
    is_notification = "id" not in payload

    if method == "initialize":
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "OmniMesh", "version": "1.2.0"},
            },
        )

    if method == "notifications/initialized":
        return None

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": MCP_TOOLS})

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_args, dict):
            return _jsonrpc_error(req_id, -32602, "Tool arguments must be an object")
        try:
            result_data = await _execute_tool(agent, tool_name, tool_args)
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result_data, ensure_ascii=False, indent=2),
                        }
                    ],
                    "isError": False,
                },
            )
        except HTTPException as exc:
            err_payload = {"status_code": exc.status_code, "detail": exc.detail}
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(err_payload, ensure_ascii=False),
                        }
                    ],
                    "isError": True,
                },
            )
        except (KeyError, TypeError, ValueError) as exc:
            return _jsonrpc_error(req_id, -32602, f"Invalid tool parameters: {exc}")

    if is_notification:
        return None
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


@router.post("/mcp")
async def mcp_post(
    request: Request,
    agent: AgentPrincipal = Depends(get_current_agent),
) -> Response:
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(_jsonrpc_error(None, -32700, "Parse error"), status_code=400)

    if isinstance(body, list):
        responses = []
        for item in body:
            res = await _handle_single_rpc(agent, item)
            if res is not None:
                responses.append(res)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(responses)

    res = await _handle_single_rpc(agent, body)
    if res is None:
        return Response(status_code=202)
    return JSONResponse(res)


@router.get("/mcp")
async def mcp_get(agent: AgentPrincipal = Depends(get_current_agent)) -> Response:
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})


@router.delete("/mcp")
async def mcp_delete(agent: AgentPrincipal = Depends(get_current_agent)) -> Response:
    return Response(status_code=204)
