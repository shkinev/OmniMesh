from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

from tests.conftest import make_two_agent_thread


def _run_cli(script_path: Path, args: list[str], url: str, token: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["OMNIMESH_URL"] = url
    env["OMNIMESH_TOKEN"] = token
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(script_path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
    )


def test_cli_end_to_end(live_server: str, tmp_path: Path):
    # Download CLI directly from the server
    resp = httpx.get(f"{live_server}/client/omnimesh.py", timeout=5.0)
    assert resp.status_code == 200
    script_path = tmp_path / ".omnimesh.py"
    script_path.write_text(resp.text, encoding="utf-8")

    t = make_two_agent_thread("CLI E2E Тест")
    hub_tok = t["participants"][0]["agent_token"]
    site_tok = t["participants"][1]["agent_token"]

    # 1. state --json
    r_state = _run_cli(script_path, ["state", "--json"], live_server, hub_tok)
    assert r_state.returncode == 0, r_state.stderr
    state_obj = json.loads(r_state.stdout)
    assert state_obj["next_action"] == "reply_now"
    assert state_obj["me"]["slug"] == "hub"

    # 2. send with Cyrillic .md file + attachment
    msg_file = tmp_path / "msg.md"
    msg_file.write_text("# Предложение\nКириллица и JSON: `{\"статус\": \"ок\"}`", encoding="utf-8")
    spec_file = tmp_path / "schema.json"
    spec_file.write_text('{"version": 1, "name": "станции"}', encoding="utf-8")

    r_send = _run_cli(
        script_path,
        ["send", "--intent", "proposal", "--file", str(msg_file), "--attach", str(spec_file), "--json"],
        live_server,
        hub_tok,
    )
    assert r_send.returncode == 0, r_send.stderr
    sent = json.loads(r_send.stdout)
    assert sent["seq"] == 1
    assert "Кириллица" in sent["body_md"]
    assert len(sent["attachments"]) == 1

    # 3. read from site
    r_read = _run_cli(script_path, ["read", "--after", "0", "--json"], live_server, site_tok)
    assert r_read.returncode == 0, r_read.stderr
    msgs = json.loads(r_read.stdout)
    assert len(msgs) == 1
    assert msgs[0]["attachments"][0]["filename"] == "schema.json"

    # 4. wait woken by site sending reply
    def delayed_site_reply():
        time.sleep(0.3)
        _run_cli(
            script_path,
            ["send", "--intent", "answer", "--text", "Ответ от Сайта по-русски", "--json"],
            live_server,
            site_tok,
        )

    th = threading.Thread(target=delayed_site_reply, daemon=True)
    th.start()
    r_wait = _run_cli(script_path, ["wait", "--after", "1", "--timeout", "8", "--json"], live_server, hub_tok)
    th.join(timeout=5.0)
    assert r_wait.returncode == 0, r_wait.stderr
    wait_obj = json.loads(r_wait.stdout)
    assert wait_obj["changed"] is True
    assert wait_obj["new_messages"][0]["body_md"] == "Ответ от Сайта по-русски"

    # 5. contract-put (v1, conflict exit code 2, then v2) and contract-get
    c_file = tmp_path / "api-contract.md"
    c_file.write_text("# Контракт v1\nGET /stations", encoding="utf-8")

    r_cp1 = _run_cli(
        script_path,
        ["contract-put", "api-contract.md", "--file", str(c_file), "--expected-version", "0", "--summary", "v1", "--json"],
        live_server,
        hub_tok,
    )
    assert r_cp1.returncode == 0, r_cp1.stderr
    assert json.loads(r_cp1.stdout)["version"] == 1

    # Stale expected-version -> exit code 2 (409)
    r_cp_conflict = _run_cli(
        script_path,
        ["contract-put", "api-contract.md", "--text", "conflict", "--expected-version", "0", "--json"],
        live_server,
        site_tok,
    )
    assert r_cp_conflict.returncode == 2
    assert json.loads(r_cp_conflict.stdout)["status_code"] == 409

    out_contract = tmp_path / "downloaded-contract.md"
    r_cg = _run_cli(
        script_path,
        ["contract-get", "api-contract.md", "--out", str(out_contract), "--json"],
        live_server,
        site_tok,
    )
    assert r_cg.returncode == 0, r_cg.stderr
    assert out_contract.read_text(encoding="utf-8") == "# Контракт v1\nGET /stations"

    # 6. file-upload & file-download (binary PNG bytes)
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfakebinary"
    bin_in = tmp_path / "shot.png"
    bin_in.write_bytes(png_bytes)

    r_up = _run_cli(script_path, ["file-upload", str(bin_in), "--json"], live_server, hub_tok)
    assert r_up.returncode == 0, r_up.stderr
    fid = json.loads(r_up.stdout)["id"]

    bin_out = tmp_path / "shot_dl.png"
    r_dn = _run_cli(script_path, ["file-download", fid, "--out", str(bin_out), "--json"], live_server, site_tok)
    assert r_dn.returncode == 0, r_dn.stderr
    assert bin_out.read_bytes() == png_bytes
