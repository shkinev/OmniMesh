#!/usr/bin/env python3
"""Publish an HTML or Markdown document to OmniMesh and print a temporary noindex link.

Pure Python 3.8+ standard library (zero external dependencies).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_URL = "{{BASE_URL}}"
TTL_RE = re.compile(r"^(\d+)\s*([mhd]?)$", re.IGNORECASE)


def _ensure_utf8() -> None:
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


def _parse_ttl_minutes(spec: str) -> int:
    m = TTL_RE.match(spec.strip())
    if not m:
        raise ValueError(f"Некорректный формат TTL '{spec}'. Примеры: 30m, 2h, 24h, 7d, 1440.")
    amount = int(m.group(1))
    unit = (m.group(2) or "m").lower()
    mult = {"m": 1, "h": 60, "d": 1440}[unit]
    minutes = amount * mult
    if minutes < 1 or minutes > 129_600:
        raise ValueError("TTL должен быть от 1 минуты (1m) до 90 дней (90d).")
    return minutes


def _resolve_config(url_arg: str | None, token_arg: str | None) -> tuple[str, str]:
    cfg_file = Path.home() / ".omnimesh" / "share.env"
    file_env = _load_env_file(cfg_file)

    url = (
        url_arg
        or os.environ.get("OMNIMESH_URL")
        or file_env.get("OMNIMESH_URL")
        or DEFAULT_URL
    ).strip().rstrip("/")

    token = (
        token_arg
        or os.environ.get("OMNIMESH_SHARE_TOKEN")
        or os.environ.get("OMNIMESH_TOKEN")
        or file_env.get("OMNIMESH_SHARE_TOKEN")
        or file_env.get("OMNIMESH_TOKEN")
        or ""
    ).strip()

    if not token:
        raise RuntimeError(
            "Не найден токен OmniMesh (OMNIMESH_SHARE_TOKEN / OMNIMESH_TOKEN). "
            f"Создайте ключ на {url}/shares и сохраните его в {cfg_file}"
        )
    return url, token


def _post_json_via_curl(url: str, token: str, body_bytes: bytes) -> dict[str, Any]:
    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    if not curl_bin:
        raise RuntimeError("curl не найден для fallback-подключения.")

    with tempfile.NamedTemporaryFile(prefix="om_share_", suffix=".json", delete=False) as tf:
        tf.write(body_bytes)
        tmp_path = Path(tf.name)

    try:
        # Pass Authorization header via curl stdin config (-K -) so token never appears in argv
        safe_token = token.replace("\\", "\\\\").replace('"', '\\"')
        curl_cfg = (
            f'header = "Authorization: Bearer {safe_token}"\n'
            'header = "Content-Type: application/json; charset=utf-8"\n'
            'header = "Accept: application/json"\n'
            'user-agent = "OmniMesh-Share-Skill/1.0"\n'
        )
        proc = subprocess.run(
            [
                curl_bin,
                "-sS",
                "--max-time",
                "60",
                "-X",
                "POST",
                "-K",
                "-",
                "--data-binary",
                f"@{tmp_path}",
                "-w",
                "\n%{http_code}",
                url,
            ],
            input=curl_cfg.encode("utf-8"),
            capture_output=True,
            timeout=65,
        )
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass

    if proc.returncode != 0:
        err_msg = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Ошибка подключения к {url}: {err_msg or f'curl exit {proc.returncode}'}")

    out_text = proc.stdout.decode("utf-8", errors="replace")
    body_part, _, code_str = out_text.rpartition("\n")
    try:
        status_code = int(code_str.strip())
    except ValueError:
        raise RuntimeError(f"Некорректный ответ сервера: {out_text[:300]}")

    if status_code >= 400:
        try:
            detail = json.loads(body_part).get("detail", body_part)
        except Exception:
            detail = body_part
        raise RuntimeError(f"HTTP {status_code}: {detail}")

    return json.loads(body_part) if body_part.strip() else {}


def _post_json(url: str, token: str, body_bytes: bytes) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=body_bytes,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "User-Agent": "OmniMesh-Share-Skill/1.0",
        },
        method="POST",
    )
    ctx: ssl.SSLContext | None = None
    try:
        import certifi  # type: ignore
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        ctx = ssl.create_default_context()

    try:
        with urllib.request.urlopen(req, timeout=60.0, context=ctx) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(raw_err).get("detail", raw_err)
        except Exception:
            detail = raw_err or exc.reason
        raise RuntimeError(f"HTTP {exc.code}: {detail}")
    except (urllib.error.URLError, ssl.SSLError, OSError):
        # Fallback to native OS TLS stack via curl (e.g. Schannel on Windows) with full cert verification
        return _post_json_via_curl(url, token, body_bytes)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="publish.py",
        description="Publish HTML or Markdown file to OmniMesh temporary noindex link.",
    )
    p.add_argument("path", nargs="?", default=None, help="Path to local .html, .htm, or .md file")
    p.add_argument("--filename", default=None, help="Filename (required with --text or --stdin)")
    p.add_argument("--text", default=None, help="Inline HTML/Markdown content")
    p.add_argument("--stdin", action="store_true", help="Read UTF-8 content from stdin")
    p.add_argument("--title", default=None, help="Document title")
    p.add_argument("--one-time", action="store_true", help="Create single-use link (1 view)")
    p.add_argument("--max-views", type=int, default=None, help="Maximum views (default: unlimited)")
    p.add_argument("--ttl", default="24h", help="TTL: e.g. 15m, 1h, 24h, 7d, or minutes (default: 24h)")
    p.add_argument("--url", default=None, help="Override OmniMesh base URL")
    p.add_argument("--token", default=None, help="Override OmniMesh token (om_pub_... or om_agt_...)")
    p.add_argument("--json", dest="as_json", action="store_true", help="Output machine-readable JSON")
    return p


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8()
    args = _build_parser().parse_args(argv)

    try:
        base_url, token = _resolve_config(args.url, args.token)
        ttl_minutes = _parse_ttl_minutes(args.ttl)

        if args.path:
            fpath = Path(args.path)
            if not fpath.is_file():
                raise RuntimeError(f"Файл не найден: {fpath}")
            content_text = fpath.read_text(encoding="utf-8")
            filename = args.filename or fpath.name
        elif args.text is not None:
            content_text = args.text
            filename = args.filename or "document.md"
        elif args.stdin:
            content_text = sys.stdin.read()
            filename = args.filename or "document.md"
        else:
            raise RuntimeError("Укажите путь к файлу, --text или --stdin.")

        payload: dict[str, Any] = {
            "filename": filename,
            "content_text": content_text,
            "one_time": bool(args.one_time),
            "ttl_minutes": ttl_minutes,
        }
        if args.title:
            payload["title"] = args.title
        if args.max_views is not None:
            payload["max_views"] = int(args.max_views)

        endpoint = "/api/v1/shares" if token.startswith("om_pub_") else "/api/v1/thread/shares"
        url = f"{base_url}{endpoint}"
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        data = _post_json(url, token, body_bytes)

        if args.as_json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            mode = (
                "одноразовая (1 просмотр)"
                if data.get("one_time")
                else (f"до {data['max_views']} просмотров" if data.get("max_views") else "многоразовая (без лимита)")
            )
            print(f"URL: {data.get('url')}")
            print(f"Title: {data.get('title')} | Format: {str(data.get('format', '')).upper()} | Mode: {mode}")
            print(f"Expires: {data.get('expires_at')} | ID: {data.get('id')}")
        return 0

    except Exception as exc:
        if args.as_json:
            print(json.dumps({"error": True, "detail": str(exc)}, ensure_ascii=False))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
