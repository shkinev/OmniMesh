from __future__ import annotations

import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from app.config import Settings, set_settings
from app.db import init_db
from app.events import event_bus
from app.main import create_app
from app.models import ParticipantCreate, ThreadCreate
from app.security import create_admin_session_cookie, rate_limiter
from app.services import notify as notify_svc
from app.services import threads as thread_svc


@pytest.fixture()
def test_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        base_url="http://testserver",
        app_secret_key="test-secret-key-for-pytest-only-32bytes",
        admin_username="admin",
        admin_password="secret-password",
        admin_master_token="master-tok-123",
        data_dir=str(tmp_path / "data"),
        max_file_size_mb=1,
        max_message_chars=50_000,
        rate_limit_per_min=1000,
        telegram_bot_token="",
        telegram_chat_id="",
        auto_archive_days=0,
        file_ttl_days=0,
    )
    set_settings(settings)
    event_bus.reset()
    rate_limiter.clear()
    notify_svc.reset_notify_throttle()
    init_db()
    return settings


@pytest.fixture()
def app(test_settings: Settings):
    return create_app()


@pytest.fixture()
async def client(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


@pytest.fixture()
async def admin_client(app, test_settings: Settings):
    cookie = create_admin_session_cookie(test_settings.admin_username)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        cookies={"omnimesh_session": cookie},
    ) as ac:
        yield ac


def make_two_agent_thread(
    title: str = "API согласование",
    mode: str = "direct",
    max_messages: int = 20,
    max_consecutive: int = 2,
    allow_collab_control: bool = True,
) -> dict[str, Any]:
    return thread_svc.create_thread(
        ThreadCreate(
            title=title,
            description_md="Согласовать API авторизации и список станций.",
            mode=mode,
            max_messages=max_messages,
            max_consecutive=max_consecutive,
            idle_timeout_min=15,
            allow_collab_control=allow_collab_control,
            participants=[
                ParticipantCreate(
                    slug="hub",
                    display_name="Хаб (Backend)",
                    role_brief="Отвечает за REST API и БД",
                    starts_first=True,
                ),
                ParticipantCreate(
                    slug="site",
                    display_name="Сайт (Frontend)",
                    role_brief="Отвечает за клиент и UI",
                    starts_first=False,
                ),
            ],
        )
    )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture()
def live_server(app):
    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            r = httpx.get(f"{url}/health", timeout=0.5)
            if r.status_code == 200:
                break
        except Exception:
            time.sleep(0.05)
    else:
        raise RuntimeError("Live test server failed to start")

    yield url

    server.should_exit = True
    thread.join(timeout=5.0)
