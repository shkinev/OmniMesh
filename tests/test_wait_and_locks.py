from __future__ import annotations

import asyncio
import time

import pytest

from app.services import threads as thread_svc
from tests.conftest import make_two_agent_thread


@pytest.mark.asyncio
async def test_wait_wakes_immediately_on_new_message(client):
    t = make_two_agent_thread()
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    async def send_delayed():
        await asyncio.sleep(0.25)
        r = await client.post(
            "/api/v1/thread/messages",
            headers=hub_h,
            json={"body_md": "Привет от Хаба!", "intent": "proposal"},
        )
        assert r.status_code == 201

    t0 = time.monotonic()
    wait_task = asyncio.create_task(
        client.get("/api/v1/thread/wait?after_seq=0&timeout=10", headers=site_h)
    )
    sender_task = asyncio.create_task(send_delayed())

    wait_resp, _ = await asyncio.gather(wait_task, sender_task)
    elapsed = time.monotonic() - t0

    assert wait_resp.status_code == 200
    data = wait_resp.json()
    assert data["changed"] is True
    assert data["timed_out"] is False
    assert len(data["new_messages"]) == 1
    assert data["new_messages"][0]["body_md"] == "Привет от Хаба!"
    assert data["state"]["next_action"] == "reply_now"
    assert elapsed < 3.0


@pytest.mark.asyncio
async def test_wait_wakes_immediately_on_admin_pause(client):
    t = make_two_agent_thread()
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    async def pause_delayed():
        await asyncio.sleep(0.2)
        thread_svc.set_thread_status(t["id"], "paused", "Админ")

    t0 = time.monotonic()
    wait_task = asyncio.create_task(
        client.get("/api/v1/thread/wait?after_seq=0&timeout=10", headers=site_h)
    )
    pause_task = asyncio.create_task(pause_delayed())

    wait_resp, _ = await asyncio.gather(wait_task, pause_task)
    elapsed = time.monotonic() - t0

    assert wait_resp.status_code == 200
    data = wait_resp.json()
    assert data["changed"] is True
    assert data["state"]["thread"]["status"] == "paused"
    assert data["state"]["next_action"] == "stop_paused"
    assert elapsed < 3.0


@pytest.mark.asyncio
async def test_contract_optimistic_lock_conflict(client):
    t = make_two_agent_thread()
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}
    site_h = {"Authorization": f"Bearer {t['participants'][1]['agent_token']}"}

    # Create v1
    r1 = await client.put(
        "/api/v1/thread/contracts/api-contract.md",
        headers=hub_h,
        json={"content_md": "v1 content", "expected_version": 0, "change_summary": "init"},
    )
    assert r1.status_code == 200
    assert r1.json()["version"] == 1

    # Both agents attempt to update based on expected_version=1
    r_hub = await client.put(
        "/api/v1/thread/contracts/api-contract.md",
        headers=hub_h,
        json={"content_md": "v2 by hub", "expected_version": 1, "change_summary": "hub edit"},
    )
    assert r_hub.status_code == 200
    assert r_hub.json()["version"] == 2

    r_site = await client.put(
        "/api/v1/thread/contracts/api-contract.md",
        headers=site_h,
        json={"content_md": "v2 by site", "expected_version": 1, "change_summary": "site edit"},
    )
    assert r_site.status_code == 409
    detail = r_site.json()["detail"]
    assert detail["current_version"] == 2
    assert detail["content_md"] == "v2 by hub"
