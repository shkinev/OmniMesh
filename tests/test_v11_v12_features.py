from __future__ import annotations

import io
import json
import zipfile

import pytest

from app.config import get_settings
from app.db import get_db
from app.models import ParticipantCreate, PresetCreate, ThreadCreate
from app.services import contracts as contract_svc
from app.services import files as file_svc
from app.services import maintenance as maint_svc
from app.services import messages as msg_svc
from app.services import notify as notify_svc
from app.services import presets as preset_svc
from app.services import threads as thread_svc
from tests.conftest import make_two_agent_thread


@pytest.mark.asyncio
async def test_mcp_streamable_http_all_tools(client):
    t = make_two_agent_thread("MCP Test")
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    # Unauthenticated MCP rejected
    assert (await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})).status_code == 401

    # initialize
    r_init = await client.post(
        "/mcp",
        headers=hub_h,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert r_init.status_code == 200
    assert r_init.json()["result"]["serverInfo"]["name"] == "OmniMesh"

    # tools/list
    r_list = await client.post(
        "/mcp",
        headers=hub_h,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    )
    tool_names = {tool["name"] for tool in r_list.json()["result"]["tools"]}
    assert tool_names == {
        "mesh_get_state",
        "mesh_read_messages",
        "mesh_wait_for_reply",
        "mesh_send_message",
        "mesh_upload_file",
        "mesh_download_file",
        "mesh_get_contract",
        "mesh_put_contract",
        "mesh_publish_share",
    }

    # mesh_get_state
    r_st = await client.post(
        "/mcp",
        headers=hub_h,
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "mesh_get_state", "arguments": {}}},
    )
    st_res = r_st.json()["result"]
    assert st_res["isError"] is False
    assert json.loads(st_res["content"][0]["text"])["next_action"] == "reply_now"

    # mesh_upload_file + mesh_download_file
    r_up = await client.post(
        "/mcp",
        headers=hub_h,
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "mesh_upload_file",
                "arguments": {"filename": "notes.md", "content_text": "Привет из MCP"},
            },
        },
    )
    fid = json.loads(r_up.json()["result"]["content"][0]["text"])["id"]

    r_dl = await client.post(
        "/mcp",
        headers=site_h,
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "mesh_download_file", "arguments": {"file_id": fid}},
        },
    )
    assert json.loads(r_dl.json()["result"]["content"][0]["text"])["content_text"] == "Привет из MCP"

    # mesh_put_contract + mesh_get_contract + conflict error
    r_put = await client.post(
        "/mcp",
        headers=hub_h,
        json={
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "mesh_put_contract",
                "arguments": {
                    "name": "openapi.yaml",
                    "content_md": "openapi: 3.1.0",
                    "expected_version": 0,
                    "change_summary": "init",
                },
            },
        },
    )
    assert json.loads(r_put.json()["result"]["content"][0]["text"])["version"] == 1

    r_conflict = await client.post(
        "/mcp",
        headers=site_h,
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "mesh_put_contract",
                "arguments": {
                    "name": "openapi.yaml",
                    "content_md": "conflict",
                    "expected_version": 0,
                    "change_summary": "oops",
                },
            },
        },
    )
    assert r_conflict.json()["result"]["isError"] is True

    # mesh_send_message + mesh_read_messages
    r_send = await client.post(
        "/mcp",
        headers=hub_h,
        json={
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "mesh_send_message",
                "arguments": {"body_md": "Проверьте openapi.yaml", "intent": "proposal", "attachment_ids": [fid]},
            },
        },
    )
    assert json.loads(r_send.json()["result"]["content"][0]["text"])["seq"] == 1

    r_read = await client.post(
        "/mcp",
        headers=site_h,
        json={
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "mesh_read_messages", "arguments": {"after_seq": 0}},
        },
    )
    msgs = json.loads(r_read.json()["result"]["content"][0]["text"])
    assert len(msgs) == 1
    assert msgs[0]["body_md"] == "Проверьте openapi.yaml"


@pytest.mark.asyncio
async def test_moderated_mode_draft_approve_and_reject(client):
    t = make_two_agent_thread("Moderated Thread", mode="moderated")
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    # Agent posts -> becomes draft (seq=None), invisible to other agent
    r1 = await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "Черновик с секретом", "intent": "proposal"},
    )
    assert r1.status_code == 201
    draft_id = r1.json()["id"]
    assert r1.json()["status"] == "draft"
    assert r1.json()["seq"] is None

    assert (await client.get("/api/v1/thread/messages?after_seq=0", headers=site_h)).json() == []
    assert (await client.get("/api/v1/thread/state", headers=hub_h)).json()["next_action"] == "wait"

    # Admin edits and approves draft -> published as seq=1
    pub = msg_svc.approve_draft_message(t["id"], draft_id, edited_body_md="Отредактированное сообщение")
    assert pub.status == "published"
    assert pub.seq == 1
    assert pub.body_md == "Отредактированное сообщение"

    site_msgs = (await client.get("/api/v1/thread/messages?after_seq=0", headers=site_h)).json()
    assert len(site_msgs) == 1
    assert site_msgs[0]["body_md"] == "Отредактированное сообщение"

    # Site submits a draft and admin rejects it
    r2 = await client.post(
        "/api/v1/thread/messages",
        headers=site_h,
        json={"body_md": "Плохой черновик", "intent": "answer"},
    )
    msg_svc.reject_draft_message(t["id"], r2.json()["id"], reason="Слишком расплывчато")

    all_msgs = (await client.get("/api/v1/thread/messages?after_seq=0", headers=site_h)).json()
    assert any(m["author_type"] == "system" and "отклонил" in m["body_md"].lower() for m in all_msgs)


@pytest.mark.asyncio
async def test_contract_diff_and_zip_export(client, admin_client):
    t = make_two_agent_thread("Diff & ZIP")
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}

    await client.put(
        "/api/v1/thread/contracts/api.md",
        headers=hub_h,
        json={"content_md": "line 1\nold line\nline 3", "expected_version": 0, "change_summary": "v1"},
    )
    await client.put(
        "/api/v1/thread/contracts/api.md",
        headers=hub_h,
        json={"content_md": "line 1\nnew line\nline 3", "expected_version": 1, "change_summary": "v2"},
    )
    await client.post(
        "/api/v1/thread/files",
        headers=hub_h,
        json={"filename": "payload.json", "content_text": '{"ok": true}'},
    )
    await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "См. контракт api.md v2", "intent": "proposal"},
    )

    diff = contract_svc.get_contract_diff(t["id"], "api.md", 1, 2)
    assert "-old line" in diff["unified_text"]
    assert "+new line" in diff["unified_text"]

    r_diff_page = await admin_client.get(f"/threads/{t['id']}/contracts/api.md?diff_from=1&diff_to=2")
    assert r_diff_page.status_code == 200
    assert "Diff: v1" in r_diff_page.text

    r_zip = await admin_client.get(f"/threads/{t['id']}/export.zip")
    assert r_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
        names = set(zf.namelist())
        assert "thread.md" in names
        assert "contracts/api.md" in names
        assert "contracts/history/api.md.v1" in names
        assert "contracts/history/api.md.v2" in names
        assert "files/payload.json" in names


@pytest.mark.asyncio
async def test_three_participants_mention_routing(client):
    t = thread_svc.create_thread(
        ThreadCreate(
            title="3-way API Sync",
            participants=[
                ParticipantCreate(slug="hub", display_name="Хаб", starts_first=True),
                ParticipantCreate(slug="site", display_name="Сайт"),
                ParticipantCreate(slug="mobile", display_name="Мобилка"),
            ],
        )
    )
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}
    mob_h = {"Authorization": f"Bearer {t['participants'][2]['agent_token']}"}

    # hub explicitly addresses @site
    r = await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "@site проверь формат ответа для таблицы.", "intent": "question"},
    )
    assert r.status_code == 201
    assert r.json()["mentions"] == ["site"]

    assert (await client.get("/api/v1/thread/state", headers=site_h)).json()["next_action"] == "reply_now"
    assert (await client.get("/api/v1/thread/state", headers=mob_h)).json()["next_action"] == "wait"
    assert (await client.get("/api/v1/thread/state", headers=hub_h)).json()["next_action"] == "wait"


def test_presets_and_ttl_maintenance(test_settings):
    pr = preset_svc.create_preset(
        PresetCreate(name="Backend Hub", slug="hub", display_name="Хаб (Backend)", role_brief="API & DB")
    )
    assert len(preset_svc.list_presets()) == 1
    preset_svc.delete_preset(pr["id"])
    assert len(preset_svc.list_presets()) == 0

    # TTL maintenance test
    t = make_two_agent_thread("Old Thread")
    f = file_svc.save_file_bytes(t["id"], "old.txt", b"stale", "admin", "Админ")

    old_ts = "2020-01-01T00:00:00Z"
    with get_db(write=True) as conn:
        conn.execute("UPDATE threads SET last_activity_at = ? WHERE id = ?", (old_ts, t["id"]))
        conn.execute("UPDATE files SET created_at = ? WHERE id = ?", (old_ts, f.id))

    test_settings.auto_archive_days = 30
    test_settings.file_ttl_days = 30
    res = maint_svc.run_maintenance_once()
    assert res["archived_threads"] == 1
    assert res["pruned_files"] == 1

    details = thread_svc.get_thread_details(t["id"])
    assert details["thread"]["status"] == "closed"
    assert len(details["files"]) == 0


@pytest.mark.asyncio
async def test_telegram_notification_called(client, test_settings, monkeypatch):
    sent_calls: list[tuple[str, str]] = []

    async def fake_send(text: str, chat_id_override: str = "") -> None:
        sent_calls.append((text, chat_id_override))

    monkeypatch.setattr(notify_svc, "_send_telegram", fake_send)
    test_settings.telegram_bot_token = "123:fake"
    test_settings.telegram_chat_id = "99999"

    t = make_two_agent_thread("Notify Test")
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}

    await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "Срочный вопрос архитектору", "intent": "need_human"},
    )
    # Yield to event loop so background task runs
    import asyncio
    await asyncio.sleep(0.05)

    assert len(sent_calls) == 1
    assert "needs_human" in sent_calls[0][0] or "требуется решение человека" in sent_calls[0][0]
    assert "Notify Test" in sent_calls[0][0]
