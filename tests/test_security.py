from __future__ import annotations

import pytest

from app.security import create_csrf_token, render_safe_markdown
from app.services import threads as thread_svc
from tests.conftest import make_two_agent_thread


@pytest.mark.asyncio
async def test_agent_token_isolation_between_threads(client):
    t1 = make_two_agent_thread("Thread 1")
    t2 = make_two_agent_thread("Thread 2")
    hub_t1_token = t1["participants"][0]["agent_token"]

    # Own thread works
    r_ok = await client.get(
        f"/api/v1/threads/{t1['id']}/state",
        headers={"Authorization": f"Bearer {hub_t1_token}"},
    )
    assert r_ok.status_code == 200

    # Other thread forbidden (403)
    r_forb = await client.get(
        f"/api/v1/threads/{t2['id']}/state",
        headers={"Authorization": f"Bearer {hub_t1_token}"},
    )
    assert r_forb.status_code == 403

    r_forb_post = await client.post(
        f"/api/v1/threads/{t2['id']}/messages",
        headers={"Authorization": f"Bearer {hub_t1_token}"},
        json={"body_md": "intrusion", "intent": "info"},
    )
    assert r_forb_post.status_code == 403

    # Missing / invalid token -> 401
    r_unauth = await client.get("/api/v1/thread/state")
    assert r_unauth.status_code == 401
    r_bad = await client.get(
        "/api/v1/thread/state",
        headers={"Authorization": "Bearer om_agt_nonexistent"},
    )
    assert r_bad.status_code == 401


@pytest.mark.asyncio
async def test_token_reissue_revokes_old_token(client):
    t = make_two_agent_thread()
    hub = t["participants"][0]
    old_token = hub["agent_token"]

    r1 = await client.get("/api/v1/thread/state", headers={"Authorization": f"Bearer {old_token}"})
    assert r1.status_code == 200

    new_token = thread_svc.reissue_participant_token(t["id"], hub["id"], token_kind="agent")
    assert new_token != old_token

    r_old = await client.get("/api/v1/thread/state", headers={"Authorization": f"Bearer {old_token}"})
    assert r_old.status_code == 401

    r_new = await client.get("/api/v1/thread/state", headers={"Authorization": f"Bearer {new_token}"})
    assert r_new.status_code == 200


@pytest.mark.asyncio
async def test_human_link_isolation_and_permissions(client):
    t1 = make_two_agent_thread("Thread A", allow_collab_control=False)
    t2 = make_two_agent_thread("Thread B")
    hum_t1 = t1["participants"][1]["human_token"]

    # Human can open own thread room
    r_room = await client.get(f"/t/{hum_t1}")
    assert r_room.status_code == 200
    assert "Thread A" in r_room.text
    assert "Thread B" not in r_room.text
    # Security headers present (Referrer-Policy protects human token!)
    assert r_room.headers.get("referrer-policy") == "no-referrer"
    assert r_room.headers.get("x-frame-options") == "DENY"
    assert r_room.headers.get("x-content-type-options") == "nosniff"

    # Human cannot access admin routes (redirects to /login or returns 401)
    r_dash = await client.get("/", follow_redirects=False)
    assert r_dash.status_code == 303 and r_dash.headers["location"] == "/login"

    r_admin_room = await client.get(f"/threads/{t2['id']}", follow_redirects=False)
    assert r_admin_room.status_code == 303

    r_presets = await client.get("/presets", follow_redirects=False)
    assert r_presets.status_code == 303

    # Human cannot control thread when allow_collab_control=False
    csrf = create_csrf_token(f"human:{hum_t1}")
    r_ctrl = await client.post(
        f"/t/{hum_t1}/control",
        data={"action": "pause", "csrf_token": csrf},
    )
    assert r_ctrl.status_code == 403


@pytest.mark.asyncio
async def test_xss_sanitization_in_messages_and_contracts(client, admin_client):
    xss_payload = (
        "# Заголовок\n\n"
        "<script>alert(1)</script>\n\n"
        '<img src="x" onerror="alert(2)">\n\n'
        '<a href="javascript:alert(4)">rawbad</a> '
        "[bad](javascript:alert(3)) and [good](https://example.com)"
    )
    rendered = render_safe_markdown(xss_payload)
    assert "<script" not in rendered
    assert "onerror" not in rendered
    assert 'href="javascript:' not in rendered
    assert 'rel="noopener noreferrer"' in rendered

    t = make_two_agent_thread()
    hub_tok = t["participants"][0]["agent_token"]

    await client.post(
        "/api/v1/thread/messages",
        headers={"Authorization": f"Bearer {hub_tok}"},
        json={"body_md": xss_payload, "intent": "proposal"},
    )
    await client.put(
        "/api/v1/thread/contracts/api-contract.md",
        headers={"Authorization": f"Bearer {hub_tok}"},
        json={"content_md": xss_payload, "expected_version": 0, "change_summary": "v1"},
    )

    r_room = await admin_client.get(f"/threads/{t['id']}")
    assert r_room.status_code == 200
    assert "<script>alert(1)</script>" not in r_room.text
    assert "onerror=" not in r_room.text
    assert 'href="javascript:' not in r_room.text

    r_contract = await admin_client.get(f"/threads/{t['id']}/contracts/api-contract.md")
    assert r_contract.status_code == 200
    # Rendered markdown body must strip script tags (raw textarea escapes them)
    assert "<script>alert(1)</script>" not in r_contract.text
    assert 'href="javascript:' not in r_contract.text


@pytest.mark.asyncio
async def test_path_traversal_and_unsafe_downloads_rejected(client):
    t = make_two_agent_thread()
    hub_tok = t["participants"][0]["agent_token"]
    headers = {"Authorization": f"Bearer {hub_tok}"}

    bad_names = [
        "../../etc/passwd",
        "..\\windows\\system.ini",
        "dir/file.md",
        ".hidden.md",
        "evil.exe",
    ]
    for name in bad_names:
        r_file = await client.post(
            "/api/v1/thread/files",
            headers=headers,
            json={"filename": name, "content_text": "nope"},
        )
        assert r_file.status_code in (400, 422), f"Expected rejection for file {name}, got {r_file.status_code}"

    for cname in ["../../etc/passwd", "sub/contract.md", ".secret"]:
        r_c = await client.put(
            f"/api/v1/thread/contracts/{cname}",
            headers=headers,
            json={"content_md": "x", "expected_version": 0, "change_summary": "bad"},
        )
        assert r_c.status_code in (400, 404, 422), f"Expected rejection for contract {cname}, got {r_c.status_code}"

    # SVG is allowed for upload, MUST be served as attachment + nosniff (never inline!)
    r_svg = await client.post(
        "/api/v1/thread/files",
        headers=headers,
        json={"filename": "diagram.svg", "content_text": "<svg><script>alert(1)</script></svg>"},
    )
    assert r_svg.status_code == 201
    fid = r_svg.json()["id"]

    r_dl = await client.get(f"/api/v1/thread/files/{fid}", headers=headers)
    assert r_dl.status_code == 200
    assert "attachment" in r_dl.headers.get("content-disposition", "").lower()
    assert r_dl.headers.get("x-content-type-options") == "nosniff"


@pytest.mark.asyncio
async def test_login_rate_limiting(client):
    csrf = create_csrf_token("login")
    statuses = []
    for _ in range(11):
        r = await client.post(
            "/login",
            data={"username": "admin", "password": "wrong", "csrf_token": csrf},
            headers={"X-Real-IP": "203.0.113.55"},
        )
        statuses.append(r.status_code)
    assert statuses[:10] == [401] * 10
    assert statuses[10] == 429
