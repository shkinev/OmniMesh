from __future__ import annotations

import asyncio
import io
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx
import pytest

from app.config import get_settings
from app.db import get_db
from app.security import create_csrf_token
from app.services import maintenance as maint_svc
from app.services import shares as share_svc
from tests.conftest import make_two_agent_thread


def _extract_token(url: str) -> str:
    return url.rstrip("/").split("/s/")[-1]


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "csrf_token input not found in HTML"
    return m.group(1)


@pytest.mark.asyncio
async def test_robots_txt_and_noindex_headers(client):
    r_rob = await client.get("/robots.txt")
    assert r_rob.status_code == 200
    assert "Disallow: /" in r_rob.text
    assert "noindex" in r_rob.headers.get("x-robots-tag", "")

    r_login = await client.get("/login")
    assert "noindex" in r_login.headers.get("x-robots-tag", "")
    assert 'name="robots" content="noindex' in r_login.text


@pytest.mark.asyncio
async def test_one_time_html_share_gate_sandbox_and_concurrency(client):
    key_info = share_svc.create_share_api_key("Test Standalone Agent")
    pub_h = {"Authorization": f"Bearer {key_info['api_key']}"}

    html_doc = "<!DOCTYPE html><html><head><title>Diagram</title></head><body><h1>Interactive SVG</h1><script>console.log('ok')</script></body></html>"
    r_create = await client.post(
        "/api/v1/shares",
        headers=pub_h,
        json={
            "filename": "architecture.html",
            "content_text": html_doc,
            "title": "Архитектура v1",
            "one_time": True,
            "ttl_minutes": 60,
        },
    )
    assert r_create.status_code == 201
    created = r_create.json()
    assert created["one_time"] is True
    assert created["max_views"] == 1
    assert created["format"] == "html"
    token = _extract_token(created["url"])

    # HEAD and repeated GET (e.g. messenger preview bots) must NOT burn one-time link or leak content
    assert (await client.head(f"/s/{token}")).status_code == 200
    r_bot = await client.get(f"/s/{token}", headers={"User-Agent": "TelegramBot (like TwitterBot)"})
    assert r_bot.status_code == 200
    assert "Interactive SVG" not in r_bot.text
    assert "Одноразовая ссылка" in r_bot.text

    r_gate = await client.get(f"/s/{token}")
    assert r_gate.status_code == 200
    assert "Interactive SVG" not in r_gate.text
    assert "noindex" in r_gate.headers.get("x-robots-tag", "")
    csrf = _extract_csrf(r_gate.text)

    # Race condition check: 5 concurrent POST /open requests -> strictly 1 succeeds, 4 get 410 Gone
    responses = await asyncio.gather(
        *[
            client.post(f"/s/{token}/open", data={"csrf_token": csrf})
            for _ in range(5)
        ]
    )
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 410, 410, 410, 410]

    winner = next(r for r in responses if r.status_code == 200)
    assert "Interactive SVG" in winner.text
    # Must inject noindex meta AND enforce sandbox CSP WITHOUT allow-same-origin
    assert 'name="robots" content="noindex' in winner.text
    assert "noindex" in winner.headers.get("x-robots-tag", "")
    csp = winner.headers.get("content-security-policy", "")
    assert csp.startswith("sandbox ")
    assert "allow-scripts" in csp
    assert "allow-same-origin" not in csp
    assert "no-store" in winner.headers.get("cache-control", "")

    # Subsequent GET/HEAD -> 410 Gone
    assert (await client.get(f"/s/{token}")).status_code == 410
    assert (await client.head(f"/s/{token}")).status_code == 410

    # One-time file must be deleted from disk immediately after consumption
    settings = get_settings()
    assert not any(settings.shares_dir.glob(f"{created['id']}_*"))


@pytest.mark.asyncio
async def test_multi_use_md_share_bot_shield_xss_and_limit(client):
    key_info = share_svc.create_share_api_key("MD Publisher")
    pub_h = {"Authorization": f"Bearer {key_info['api_key']}"}

    md_doc = "# Отчёт\n\n<script>alert(1)</script>\n\n**Всё готово!**"
    r_create = await client.post(
        "/api/v1/shares",
        headers=pub_h,
        files={"file": ("report.md", md_doc.encode("utf-8"), "text/markdown")},
        data={"title": "Ежедневный отчёт", "max_views": "2", "ttl_minutes": "120"},
    )
    assert r_create.status_code == 201
    created = r_create.json()
    assert created["one_time"] is False
    assert created["max_views"] == 2
    token = _extract_token(created["url"])

    # Search/preview bot does NOT burn view and gets no content
    r_bot = await client.get(f"/s/{token}", headers={"User-Agent": "Googlebot/2.1"})
    assert r_bot.status_code == 200
    assert "Всё готово" not in r_bot.text
    assert "noindex" in r_bot.headers.get("x-robots-tag", "")

    # View #1 (real browser)
    r1 = await client.get(f"/s/{token}", headers={"User-Agent": "Mozilla/5.0"})
    assert r1.status_code == 200
    assert "Всё готово!" in r1.text
    assert "<script>alert(1)</script>" not in r1.text

    # View #2
    r2 = await client.get(f"/s/{token}", headers={"User-Agent": "Mozilla/5.0"})
    assert r2.status_code == 200

    # View #3 -> exhausted (410 Gone)
    r3 = await client.get(f"/s/{token}", headers={"User-Agent": "Mozilla/5.0"})
    assert r3.status_code == 410


@pytest.mark.asyncio
async def test_share_ttl_expiry_revoke_validation_and_key_revocation(client):
    key_info = share_svc.create_share_api_key("Temp Key")
    pub_h = {"Authorization": f"Bearer {key_info['api_key']}"}

    # Disallowed extensions rejected
    for bad in ("script.js", "vector.svg", "archive.zip", "../evil.html"):
        r_bad = await client.post(
            "/api/v1/shares",
            headers=pub_h,
            json={"filename": bad, "content_text": "nope", "ttl_minutes": 30},
        )
        assert r_bad.status_code in (400, 422)

    # Create share, backdate expires_at -> 410 Gone + maintenance purges file
    r_exp = await client.post(
        "/api/v1/shares",
        headers=pub_h,
        json={"filename": "exp.md", "content_text": "# Temp", "ttl_minutes": 10},
    )
    assert r_exp.status_code == 201
    exp_data = r_exp.json()
    exp_tok = _extract_token(exp_data["url"])

    with get_db(write=True) as conn:
        conn.execute("UPDATE shares SET expires_at = '2020-01-01T00:00:00Z' WHERE id = ?", (exp_data["id"],))

    assert (await client.get(f"/s/{exp_tok}", headers={"User-Agent": "Mozilla/5.0"})).status_code == 410
    maint_res = maint_svc.run_maintenance_once()
    assert maint_res["purged_shares"] >= 1

    # Revoke active share via API
    r_rev = await client.post(
        "/api/v1/shares",
        headers=pub_h,
        json={"filename": "rev.md", "content_text": "# Revoke me", "ttl_minutes": 60},
    )
    rev_data = r_rev.json()
    rev_tok = _extract_token(rev_data["url"])
    assert (await client.delete(f"/api/v1/shares/{rev_data['id']}", headers=pub_h)).status_code == 204
    assert (await client.get(f"/s/{rev_tok}", headers={"User-Agent": "Mozilla/5.0"})).status_code == 410

    # Revoking API key blocks further publishing
    share_svc.revoke_share_api_key(key_info["id"])
    r_after = await client.post(
        "/api/v1/shares",
        headers=pub_h,
        json={"filename": "denied.md", "content_text": "denied", "ttl_minutes": 60},
    )
    assert r_after.status_code == 401


@pytest.mark.asyncio
async def test_thread_agent_rest_and_mcp_publish_share(client):
    t = make_two_agent_thread("Share in Thread")
    hub_h = {"Authorization": f"Bearer {t['participants'][0]['agent_token']}"}

    # REST /api/v1/thread/shares
    r_rest = await client.post(
        "/api/v1/thread/shares",
        headers=hub_h,
        json={"filename": "spec.md", "content_text": "# Спецификация", "ttl_minutes": 60},
    )
    assert r_rest.status_code == 201
    assert r_rest.json()["thread_id"] == t["id"]

    # MCP mesh_publish_share
    r_mcp = await client.post(
        "/mcp",
        headers=hub_h,
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "mesh_publish_share",
                "arguments": {
                    "filename": "flow.html",
                    "content_text": "<html><body><p>MCP Flow</p></body></html>",
                    "title": "MCP Diagram",
                    "one_time": True,
                    "ttl_minutes": 30,
                },
            },
        },
    )
    assert r_mcp.status_code == 200
    mcp_res = r_mcp.json()["result"]
    assert mcp_res["isError"] is False
    share_obj = json.loads(mcp_res["content"][0]["text"])
    assert share_obj["one_time"] is True
    assert "/s/om_shr_" in share_obj["url"]


def test_cli_share_command_for_both_thread_and_standalone_tokens(live_server: str, test_settings, tmp_path: Path):
    test_settings.base_url = live_server
    resp = httpx.get(f"{live_server}/client/omnimesh.py", timeout=5.0)
    assert resp.status_code == 200
    script_path = tmp_path / ".omnimesh.py"
    script_path.write_text(resp.text, encoding="utf-8")

    html_file = tmp_path / "demo.html"
    html_file.write_text("<!DOCTYPE html><html><body><h1>Привет из CLI</h1></body></html>", encoding="utf-8")

    # 1. Standalone om_pub_ key
    key_info = share_svc.create_share_api_key("CLI Standalone")
    env = os.environ.copy()
    env["OMNIMESH_URL"] = live_server
    env["OMNIMESH_TOKEN"] = key_info["api_key"]
    env["PYTHONIOENCODING"] = "utf-8"

    r1 = subprocess.run(
        [sys.executable, str(script_path), "share", str(html_file), "--ttl", "30", "--title", "Демо HTML", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert r1.returncode == 0, r1.stderr
    out1 = json.loads(r1.stdout)
    assert out1["url"].startswith(f"{live_server}/s/om_shr_")

    # Open the published URL
    r_open = httpx.get(out1["url"], headers={"User-Agent": "Mozilla/5.0"}, timeout=5.0)
    assert r_open.status_code == 200
    assert "Привет из CLI" in r_open.text
    assert "sandbox " in r_open.headers.get("content-security-policy", "")

    # 2. Thread agent om_agt_ token
    t = make_two_agent_thread("CLI Share Thread")
    env["OMNIMESH_TOKEN"] = t["participants"][0]["agent_token"]
    r2 = subprocess.run(
        [sys.executable, str(script_path), "share", str(html_file), "--one-time", "--ttl", "15", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=15,
    )
    assert r2.returncode == 0, r2.stderr
    out2 = json.loads(r2.stdout)
    assert out2["one_time"] is True
    assert out2["thread_id"] == t["id"]


@pytest.mark.asyncio
async def test_per_key_share_isolation(client, admin_client):
    key_a = share_svc.create_share_api_key("Colleague A")
    key_b = share_svc.create_share_api_key("Colleague B")
    h_a = {"Authorization": f"Bearer {key_a['api_key']}"}
    h_b = {"Authorization": f"Bearer {key_b['api_key']}"}

    r_a = await client.post(
        "/api/v1/shares",
        headers=h_a,
        json={"filename": "a.md", "content_text": "Only A", "ttl_minutes": 60},
    )
    r_b = await client.post(
        "/api/v1/shares",
        headers=h_b,
        json={"filename": "b.md", "content_text": "Only B", "ttl_minutes": 60},
    )
    id_a = r_a.json()["id"]
    id_b = r_b.json()["id"]

    # Key A only lists its own share; Key B only lists its own share
    list_a = (await client.get("/api/v1/shares", headers=h_a)).json()
    list_b = (await client.get("/api/v1/shares", headers=h_b)).json()
    assert [s["id"] for s in list_a] == [id_a]
    assert [s["id"] for s in list_b] == [id_b]

    # Key B CANNOT delete Key A's share -> 403 Forbidden
    r_forb = await client.delete(f"/api/v1/shares/{id_a}", headers=h_b)
    assert r_forb.status_code == 403

    # Admin sees all and can delete any share
    list_admin = (await admin_client.get("/api/v1/shares")).json()
    assert {s["id"] for s in list_admin} >= {id_a, id_b}
    assert (await admin_client.delete(f"/api/v1/shares/{id_a}")).status_code == 204


@pytest.mark.asyncio
async def test_skill_download_endpoints_and_colleague_prompt(client, admin_client):
    r_md = await client.get("/client/skill/omnimesh-share/SKILL.md")
    assert r_md.status_code == 200
    assert "name: omnimesh-share" in r_md.text
    assert "{{BASE_URL}}" not in r_md.text
    assert "http://testserver" in r_md.text

    r_py = await client.get("/client/skill/omnimesh-share/scripts/publish.py")
    assert r_py.status_code == 200
    assert "{{BASE_URL}}" not in r_py.text
    assert 'DEFAULT_URL = "http://testserver"' in r_py.text

    r_zip = await client.get("/client/omnimesh-share.zip")
    assert r_zip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
        names = set(zf.namelist())
        assert names == {"omnimesh-share/SKILL.md", "omnimesh-share/scripts/publish.py"}

    # Admin creates a key on /shares -> page includes ready-to-copy colleague agent prompt
    csrf = create_csrf_token("admin_shares")
    r_key = await admin_client.post(
        "/shares/keys",
        data={"name": "Коллега Иван", "csrf_token": csrf},
    )
    assert r_key.status_code == 200
    assert 'id="skill-install-prompt"' in r_key.text
    assert "/client/skill/omnimesh-share/SKILL.md" in r_key.text
    assert "/client/skill/omnimesh-share/scripts/publish.py" in r_key.text
    assert "OMNIMESH_SHARE_TOKEN=om_pub_" in r_key.text
