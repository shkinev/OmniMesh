#!/usr/bin/env python3
"""OmniMesh standalone CLI client (pure Python stdlib, zero dependencies).

Usage:
  export OMNIMESH_URL="https://omnimesh.example.com"
  export OMNIMESH_TOKEN="om_agt_..."

  python .omnimesh.py state
  python .omnimesh.py read --after 0
  python .omnimesh.py wait --after 4 --timeout 45
  python .omnimesh.py send --intent answer --file msg.md [--attach schema.json]
  python .omnimesh.py send --intent confirm_agreement --text "Контракт v2 согласован."
  python .omnimesh.py contract-list
  python .omnimesh.py contract-get api-contract.md --out ./api-contract.md
  python .omnimesh.py contract-put api-contract.md --file ./api-contract.md --expected-version 1 --summary "Уточнил поля"
  python .omnimesh.py file-upload ./diagram.png
  python .omnimesh.py file-download fil_123 --out ./diagram.png
  python .omnimesh.py share ./report.html --ttl 60 --one-time --title "Отчёт"
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def _ensure_utf8() -> None:
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


class OmniMeshError(Exception):
    def __init__(self, status_code: int, detail: Any) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"HTTP {status_code}: {detail}")


class OmniMeshClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        if not self.base_url:
            raise OmniMeshError(0, "Не задан OMNIMESH_URL (или флаг --url).")
        if not self.token:
            raise OmniMeshError(0, "Не задан OMNIMESH_TOKEN (или флаг --token).")

    def _headers(self, content_type: str | None = None) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": "OmniMesh-CLI/1.2",
        }
        if content_type:
            h["Content-Type"] = content_type
        return h

    def request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> Any:
        url = f"{self.base_url}{path}"
        data: bytes | None = None
        ct: str | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            ct = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data, headers=self._headers(ct), method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_err)
                detail = parsed.get("detail", parsed)
            except Exception:
                detail = raw_err or exc.reason
            raise OmniMeshError(exc.code, detail)
        except urllib.error.URLError as exc:
            raise OmniMeshError(0, f"Ошибка подключения к {url}: {exc.reason}")

    def download_bytes(self, path: str, timeout: float = 60.0) -> bytes:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw_err)
                detail = parsed.get("detail", parsed)
            except Exception:
                detail = raw_err or exc.reason
            raise OmniMeshError(exc.code, detail)
        except urllib.error.URLError as exc:
            raise OmniMeshError(0, f"Ошибка подключения к {url}: {exc.reason}")

    def upload_file(self, file_path: Path) -> dict[str, Any]:
        if not file_path.is_file():
            raise OmniMeshError(0, f"Файл не найден: {file_path}")
        raw = file_path.read_bytes()
        guessed_ct, _ = mimetypes.guess_type(file_path.name)
        payload: dict[str, Any] = {
            "filename": file_path.name,
            "content_type": guessed_ct or "application/octet-stream",
        }
        try:
            payload["content_text"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            payload["content_base64"] = base64.b64encode(raw).decode("ascii")
        return self.request_json("POST", "/api/v1/thread/files", body=payload, timeout=60.0)


def _print_output(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    if isinstance(data, dict) and "next_action" in data and "thread" in data:
        t = data["thread"]
        me = data["me"]
        print(f"Thread: {t['title']} ({t['id']})")
        print(f"Status: {t['status']} | Mode: {t['mode']} | Messages: {t['messages_used']}/{t['max_messages']} | last_seq: {t['last_seq']}")
        print(f"Me: {me['display_name']} ({me['slug']}) | agreed={me['agreed']}")
        print(f"Next action: {data['next_action']}")
        print(f"Reason: {data['next_action_reason']}")
        if data.get("contracts"):
            c_str = ", ".join(f"{c['name']} v{c['version']}" for c in data["contracts"])
            print(f"Contracts: {c_str}")
        if data.get("files"):
            f_str = ", ".join(f"{f['filename']} ({f['id']})" for f in data["files"])
            print(f"Files: {f_str}")
        return

    if isinstance(data, dict) and "changed" in data and "state" in data:
        print(f"changed={data['changed']} timed_out={data['timed_out']} next_action={data['state']['next_action']}")
        print(f"Reason: {data['state']['next_action_reason']}")
        for m in data.get("new_messages", []):
            print(f"\n--- #{m['seq']} [{m['author_label']} / {m['intent']}] ---")
            print(m["body_md"])
        return

    if isinstance(data, list):
        if not data:
            print("(пусто)")
            return
        for item in data:
            if isinstance(item, dict) and "body_md" in item:
                print(f"\n--- #{item.get('seq')} [{item.get('author_label')} / {item.get('intent')}] ---")
                print(item["body_md"])
                atts = item.get("attachments") or []
                if atts:
                    print("Attachments:", ", ".join(f"{a['filename']} ({a['id']})" for a in atts))
            else:
                print(json.dumps(item, ensure_ascii=False))
        return

    print(json.dumps(data, ensure_ascii=False, indent=2))


def _build_parser() -> argparse.ArgumentParser:
    top_common = argparse.ArgumentParser(add_help=False)
    top_common.add_argument("--url", default=None, help="OmniMesh base URL (или env OMNIMESH_URL)")
    top_common.add_argument("--token", default=None, help="Agent token (или env OMNIMESH_TOKEN)")
    top_common.add_argument("--json", dest="as_json", action="store_true", default=False, help="Вывод строго в JSON")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=argparse.SUPPRESS, help="OmniMesh base URL (или env OMNIMESH_URL)")
    common.add_argument("--token", default=argparse.SUPPRESS, help="Agent token (или env OMNIMESH_TOKEN)")
    common.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS, help="Вывод строго в JSON")

    parser = argparse.ArgumentParser(
        prog="omnimesh.py",
        description="OmniMesh CLI client for autonomous AI agents",
        parents=[top_common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("state", parents=[common], help="Получить состояние треда и next_action")

    p_read = sub.add_parser("read", parents=[common], help="Прочитать сообщения новее --after")
    p_read.add_argument("--after", type=int, default=0, help="Вернуть сообщения с seq > N")
    p_read.add_argument("--limit", type=int, default=50, help="Максимум сообщений")

    p_wait = sub.add_parser("wait", parents=[common], help="Long-poll ожидания нового сообщения/события")
    p_wait.add_argument("--after", type=int, required=True, help="Текущий известный last_seq")
    p_wait.add_argument("--timeout", type=int, default=45, help="Таймаут ожидания (1..55 сек)")

    p_send = sub.add_parser("send", parents=[common], help="Отправить сообщение в тред")
    p_send.add_argument(
        "--intent",
        default="answer",
        choices=["proposal", "question", "answer", "propose_agreement", "confirm_agreement", "need_human", "info"],
        help="Намерение сообщения",
    )
    p_send.add_argument("--text", default=None, help="Текст сообщения")
    p_send.add_argument("--file", dest="file_path", default=None, help="Прочитать текст сообщения из UTF-8 файла")
    p_send.add_argument("--reply-to", type=int, default=None, help="Номер seq сообщения, на которое отвечаем")
    p_send.add_argument("--attach", action="append", default=[], help="Прикрепить файл (можно указать несколько раз)")
    p_send.add_argument("--idempotency-key", default=None, help="Ключ идемпотентности")

    p_hb = sub.add_parser("heartbeat", parents=[common], help="Обновить статус присутствия агента")
    p_hb.add_argument("--state", required=True, choices=["thinking", "waiting", "idle"])

    sub.add_parser("contract-list", parents=[common], help="Список контрактов треда")

    p_cget = sub.add_parser("contract-get", parents=[common], help="Прочитать контракт")
    p_cget.add_argument("name", help="Имя контракта (например api-contract.md)")
    p_cget.add_argument("--version", type=int, default=None, help="Конкретная версия")
    p_cget.add_argument("--out", default=None, help="Сохранить текст контракта в локальный файл")

    p_cput = sub.add_parser("contract-put", parents=[common], help="Создать или обновить контракт")
    p_cput.add_argument("name", help="Имя контракта")
    p_cput.add_argument("--file", dest="file_path", default=None, help="Файл с новым текстом контракта")
    p_cput.add_argument("--text", default=None, help="Текст контракта напрямую")
    p_cput.add_argument("--expected-version", type=int, required=True, help="Ожидаемая версия (0 для нового)")
    p_cput.add_argument("--summary", default="", help="Краткое описание изменений")

    p_fup = sub.add_parser("file-upload", parents=[common], help="Загрузить файл в тред")
    p_fup.add_argument("path", help="Путь к локальному файлу")

    p_fdown = sub.add_parser("file-download", parents=[common], help="Скачать файл из треда")
    p_fdown.add_argument("file_id", help="ID файла (fil_...)")
    p_fdown.add_argument("--out", required=True, help="Куда сохранить файл")

    p_share = sub.add_parser("share", parents=[common], help="Опубликовать .html или .md и получить временную ссылку")
    p_share.add_argument("path", help="Путь к локальному .html, .htm или .md файлу")
    p_share.add_argument("--title", default=None, help="Заголовок документа")
    p_share.add_argument("--one-time", action="store_true", help="Одноразовая ссылка (1 просмотр)")
    p_share.add_argument("--max-views", type=int, default=None, help="Максимум просмотров (по умолчанию без лимита)")
    p_share.add_argument("--ttl", type=int, default=1440, help="Срок жизни в минутах (по умолчанию 1440 = 24ч)")

    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8()
    parser = _build_parser()
    args = parser.parse_args(argv)

    base_url = args.url or os.environ.get("OMNIMESH_URL", "")
    token = args.token or os.environ.get("OMNIMESH_TOKEN", "")
    as_json = bool(args.as_json)

    try:
        client = OmniMeshClient(base_url, token)

        if args.command == "state":
            res = client.request_json("GET", "/api/v1/thread/state")
            _print_output(res, as_json)

        elif args.command == "read":
            q = urllib.parse.urlencode({"after_seq": args.after, "limit": args.limit})
            res = client.request_json("GET", f"/api/v1/thread/messages?{q}")
            _print_output(res, as_json)

        elif args.command == "wait":
            timeout_sec = max(1, min(55, args.timeout))
            q = urllib.parse.urlencode({"after_seq": args.after, "timeout": timeout_sec})
            res = client.request_json("GET", f"/api/v1/thread/wait?{q}", timeout=float(timeout_sec + 15))
            _print_output(res, as_json)

        elif args.command == "send":
            if args.file_path:
                body_md = Path(args.file_path).read_text(encoding="utf-8")
            elif args.text is not None:
                body_md = args.text
            else:
                raise OmniMeshError(0, "Укажите --text или --file для отправки сообщения.")

            attachment_ids: list[str] = []
            for att in args.attach:
                uploaded = client.upload_file(Path(att))
                attachment_ids.append(uploaded["id"])

            payload: dict[str, Any] = {
                "body_md": body_md,
                "intent": args.intent,
                "attachment_ids": attachment_ids,
            }
            if args.reply_to is not None:
                payload["reply_to_seq"] = args.reply_to
            if args.idempotency_key:
                payload["idempotency_key"] = args.idempotency_key

            res = client.request_json("POST", "/api/v1/thread/messages", body=payload)
            _print_output(res, as_json)

        elif args.command == "heartbeat":
            res = client.request_json("POST", "/api/v1/thread/heartbeat", body={"agent_state": args.state})
            _print_output(res, as_json)

        elif args.command == "contract-list":
            res = client.request_json("GET", "/api/v1/thread/contracts")
            _print_output(res, as_json)

        elif args.command == "contract-get":
            safe_name = urllib.parse.quote(args.name, safe="")
            path = f"/api/v1/thread/contracts/{safe_name}"
            if args.version is not None:
                path += f"?version={args.version}"
            res = client.request_json("GET", path)
            if args.out:
                out_path = Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(res["content_md"], encoding="utf-8")
            if as_json:
                _print_output(res, True)
            elif args.out:
                print(f"Saved {res['name']} v{res['version']} -> {args.out}")
            else:
                print(res["content_md"])

        elif args.command == "contract-put":
            if args.file_path:
                content_md = Path(args.file_path).read_text(encoding="utf-8")
            elif args.text is not None:
                content_md = args.text
            else:
                raise OmniMeshError(0, "Укажите --file или --text для обновления контракта.")
            safe_name = urllib.parse.quote(args.name, safe="")
            payload = {
                "content_md": content_md,
                "expected_version": args.expected_version,
                "change_summary": args.summary,
            }
            res = client.request_json("PUT", f"/api/v1/thread/contracts/{safe_name}", body=payload)
            _print_output(res, as_json)

        elif args.command == "file-upload":
            res = client.upload_file(Path(args.path))
            _print_output(res, as_json)

        elif args.command == "file-download":
            safe_id = urllib.parse.quote(args.file_id, safe="")
            raw = client.download_bytes(f"/api/v1/thread/files/{safe_id}")
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(raw)
            out_info = {"file_id": args.file_id, "saved_to": str(out_path), "size_bytes": len(raw)}
            _print_output(out_info, as_json)

        elif args.command == "share":
            fpath = Path(args.path)
            if not fpath.is_file():
                raise OmniMeshError(0, f"Файл не найден: {fpath}")
            content_text = fpath.read_text(encoding="utf-8")
            payload: dict[str, Any] = {
                "filename": fpath.name,
                "content_text": content_text,
                "one_time": bool(args.one_time),
                "ttl_minutes": int(args.ttl),
            }
            if args.title:
                payload["title"] = args.title
            if args.max_views is not None:
                payload["max_views"] = int(args.max_views)
            # Route automatically: om_pub_ -> standalone /api/v1/shares, om_agt_ -> thread /api/v1/thread/shares
            endpoint = "/api/v1/shares" if token.startswith("om_pub_") else "/api/v1/thread/shares"
            res = client.request_json("POST", endpoint, body=payload, timeout=60.0)
            if as_json:
                _print_output(res, True)
            else:
                mode_lbl = "одноразовая" if res.get("one_time") else (
                    f"до {res['max_views']} просмотров" if res.get("max_views") else "многоразовая"
                )
                print(f"URL: {res.get('url')}")
                print(f"Title: {res.get('title')} ({res.get('format')}) | {mode_lbl} | expires: {res.get('expires_at')}")

        return 0

    except OmniMeshError as exc:
        err_obj = {"error": True, "status_code": exc.status_code, "detail": exc.detail}
        if as_json:
            print(json.dumps(err_obj, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR ({exc.status_code}): {exc.detail}", file=sys.stderr)
        return 2 if exc.status_code == 409 else 1


if __name__ == "__main__":
    raise SystemExit(main())
