from __future__ import annotations

import pytest

from app.services import messages as msg_svc
from app.services import threads as thread_svc
from tests.conftest import make_two_agent_thread


@pytest.mark.asyncio
async def test_full_two_agent_agreement_cycle(client):
    t = make_two_agent_thread()
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    # Initial state: hub starts first, site waits
    s_hub = (await client.get("/api/v1/thread/state", headers=hub_h)).json()
    s_site = (await client.get("/api/v1/thread/state", headers=site_h)).json()
    assert s_hub["next_action"] == "reply_now"
    assert s_site["next_action"] == "wait"

    # 1. hub sends proposal
    r1 = await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "Предлагаю GET /api/stations -> {items: [...]}", "intent": "proposal"},
    )
    assert r1.status_code == 201
    assert r1.json()["seq"] == 1

    assert (await client.get("/api/v1/thread/state", headers=hub_h)).json()["next_action"] == "wait"
    assert (await client.get("/api/v1/thread/state", headers=site_h)).json()["next_action"] == "reply_now"

    # 2. site answers
    r2 = await client.post(
        "/api/v1/thread/messages",
        headers=site_h,
        json={"body_md": "Ок, добавь поле `total` в ответ.", "intent": "answer", "reply_to_seq": 1},
    )
    assert r2.status_code == 201

    # 3. hub publishes contract.md v1
    rc = await client.put(
        "/api/v1/thread/contracts/contract.md",
        headers=hub_h,
        json={"content_md": "# Contract v1\nGET /api/stations -> {items, total}", "expected_version": 0, "change_summary": "v1"},
    )
    assert rc.status_code == 200
    assert rc.json()["version"] == 1

    # 4. site confirms agreement
    r3 = await client.post(
        "/api/v1/thread/messages",
        headers=site_h,
        json={"body_md": "Контракт v1 устраивает.", "intent": "confirm_agreement"},
    )
    assert r3.status_code == 201
    s_mid = (await client.get("/api/v1/thread/state", headers=hub_h)).json()
    assert s_mid["thread"]["status"] == "active"
    assert s_mid["next_action"] == "reply_now"

    # 5. hub confirms agreement -> thread becomes agreed!
    r4 = await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "Фиксируем v1.", "intent": "confirm_agreement"},
    )
    assert r4.status_code == 201

    s_hub_end = (await client.get("/api/v1/thread/state", headers=hub_h)).json()
    s_site_end = (await client.get("/api/v1/thread/state", headers=site_h)).json()
    assert s_hub_end["thread"]["status"] == "agreed"
    assert s_hub_end["next_action"] == "stop_agreed"
    assert s_site_end["next_action"] == "stop_agreed"


@pytest.mark.asyncio
async def test_anti_stale_agreement_reset_on_contract_update(client):
    t = make_two_agent_thread()
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    await client.put(
        "/api/v1/thread/contracts/contract.md",
        headers=hub_h,
        json={"content_md": "v1", "expected_version": 0, "change_summary": "v1"},
    )
    # site confirms agreement
    r_conf = await client.post(
        "/api/v1/thread/messages",
        headers=site_h,
        json={"body_md": "Согласен с v1", "intent": "confirm_agreement"},
    )
    assert r_conf.status_code == 201
    s_before = (await client.get("/api/v1/thread/state", headers=site_h)).json()
    assert s_before["me"]["agreed"] is True

    # hub updates contract to v2 -> MUST reset site.agreed to False!
    r_put = await client.put(
        "/api/v1/thread/contracts/contract.md",
        headers=hub_h,
        json={"content_md": "v2 with breaking change", "expected_version": 1, "change_summary": "breaking"},
    )
    assert r_put.status_code == 200
    assert r_put.json()["version"] == 2

    s_after = (await client.get("/api/v1/thread/state", headers=site_h)).json()
    assert s_after["me"]["agreed"] is False

    # System event about reset must exist
    msgs = (await client.get("/api/v1/thread/messages?after_seq=0", headers=site_h)).json()
    assert any(m["author_type"] == "system" and "сброшено" in m["body_md"].lower() for m in msgs)


@pytest.mark.asyncio
async def test_need_human_and_human_resume(client):
    t = make_two_agent_thread()
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    r = await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "Нужно решение: JWT или HttpOnly cookie?", "intent": "need_human"},
    )
    assert r.status_code == 201

    assert (await client.get("/api/v1/thread/state", headers=hub_h)).json()["next_action"] == "stop_needs_human"
    assert (await client.get("/api/v1/thread/state", headers=site_h)).json()["next_action"] == "stop_needs_human"

    # Agents blocked while needs_human
    r_blk = await client.post(
        "/api/v1/thread/messages",
        headers=site_h,
        json={"body_md": "Попробую ответить", "intent": "answer"},
    )
    assert r_blk.status_code == 409

    # Human replies and resumes thread
    msg_svc.post_human_message(
        thread_id=t["id"],
        author_type="admin",
        author_label="Админ",
        body_md="Используем HttpOnly cookie.",
        resume_thread=True,
    )

    s_site = (await client.get("/api/v1/thread/state", headers=site_h)).json()
    assert s_site["thread"]["status"] == "active"
    assert s_site["next_action"] == "reply_now"


@pytest.mark.asyncio
async def test_guardrails_max_consecutive_and_max_messages(client):
    t = make_two_agent_thread(max_messages=4, max_consecutive=2)
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    # hub sends 2 consecutive messages -> OK
    assert (await client.post("/api/v1/thread/messages", headers=hub_h, json={"body_md": "msg 1", "intent": "proposal"})).status_code == 201
    assert (await client.post("/api/v1/thread/messages", headers=hub_h, json={"body_md": "msg 2", "intent": "info"})).status_code == 201

    # 3rd consecutive from hub -> 409 Conflict
    r_consec = await client.post("/api/v1/thread/messages", headers=hub_h, json={"body_md": "msg 3", "intent": "info"})
    assert r_consec.status_code == 409

    # site sends 2 messages -> reaches max_messages=4 -> status limit_reached
    assert (await client.post("/api/v1/thread/messages", headers=site_h, json={"body_md": "reply 1", "intent": "answer"})).status_code == 201
    assert (await client.post("/api/v1/thread/messages", headers=site_h, json={"body_md": "reply 2", "intent": "info"})).status_code == 201

    s_lim = (await client.get("/api/v1/thread/state", headers=hub_h)).json()
    assert s_lim["thread"]["status"] == "limit_reached"
    assert s_lim["next_action"] == "stop_limit_reached"

    # Next message rejected with 409
    r_lim = await client.post("/api/v1/thread/messages", headers=hub_h, json={"body_md": "over limit", "intent": "answer"})
    assert r_lim.status_code == 409

    # Extending limit resumes thread
    thread_svc.extend_thread_limit(t["id"], 10, "Админ")
    s_ext = (await client.get("/api/v1/thread/state", headers=hub_h)).json()
    assert s_ext["thread"]["status"] == "active"
    assert s_ext["thread"]["max_messages"] == 14


@pytest.mark.asyncio
async def test_idempotency_key_and_duplicate_detector(client):
    t = make_two_agent_thread()
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}

    r1 = await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "Уникальное сообщение", "intent": "proposal", "idempotency_key": "key-abc-1"},
    )
    assert r1.status_code == 201
    seq1 = r1.json()["seq"]

    # Retry with same idempotency key -> 200, same message, no seq bump
    r2 = await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "Уникальное сообщение", "intent": "proposal", "idempotency_key": "key-abc-1"},
    )
    assert r2.status_code == 200
    assert r2.json()["id"] == r1.json()["id"]
    assert r2.json()["seq"] == seq1

    state = (await client.get("/api/v1/thread/state", headers=hub_h)).json()
    assert state["thread"]["messages_used"] == 1

    # Duplicate identical body without matching idempotency_key -> 409
    r_dup = await client.post(
        "/api/v1/thread/messages",
        headers=hub_h,
        json={"body_md": "Уникальное сообщение", "intent": "proposal"},
    )
    assert r_dup.status_code == 409
