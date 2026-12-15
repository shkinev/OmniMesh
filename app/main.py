from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles

from app.db import init_db
from app.routers import api_v1, client_script, mcp_router, shares, web_ui
from app.services.maintenance import maintenance_loop
from app.services.notify import set_main_event_loop

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    set_main_event_loop(asyncio.get_running_loop())
    maint_task = asyncio.create_task(maintenance_loop(interval_seconds=3600))
    try:
        yield
    finally:
        maint_task.cancel()
        try:
            await maint_task
        except asyncio.CancelledError:
            pass
        set_main_event_loop(None)


def create_app() -> FastAPI:
    app = FastAPI(
        title="OmniMesh",
        version="1.2.0",
        description="Self-hosted hub for autonomous AI agent collaboration",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        set_main_event_loop(asyncio.get_running_loop())
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive, nosnippet, noimageindex")
        if request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if not request.url.path.startswith("/docs") and not request.url.path.startswith("/redoc"):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
            )
        return response

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(api_v1.router)
    app.include_router(mcp_router.router)
    app.include_router(client_script.router)
    app.include_router(shares.router)
    app.include_router(web_ui.router)
    return app


app = create_app()
