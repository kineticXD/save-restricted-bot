"""Production FastAPI web server for health checks and authenticated status."""
from __future__ import annotations

import hmac
import html
from typing import Callable

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from config import OWNER_ID, WEB_AUTH_TOKEN
from storage import get_transfer_stats, ping_storage


def create_web_app(get_state: Callable[[], str]) -> FastAPI:
    app = FastAPI(title="Waguri", docs_url=None, redoc_url=None)

    @app.get("/", response_class=HTMLResponse)
    async def home() -> str:
        state = str(get_state() or "unknown")
        ready = state == "running"
        safe_state = html.escape(state)
        return (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'><title>Waguri</title>"
            "<style>:root{color-scheme:dark}body{margin:0;min-height:100vh;display:grid;place-items:center;"
            "font:16px/1.5 system-ui,sans-serif;color:#e5e7eb;background:#0b1020}main{width:min(540px,92%);"
            "padding:28px;border:1px solid #334155;border-radius:20px;background:#111827}</style></head>"
            f"<body><main><h1>Waguri</h1><p>State: <b>{safe_state}</b> ({'READY' if ready else 'STARTING'})</p>"
            "<p>Open Telegram and use <b>/menu</b>.</p></main></body></html>"
        )

    @app.get("/health")
    async def health() -> JSONResponse:
        db_ok = ping_storage()
        state = get_state()
        return JSONResponse(
            {
                "ok": db_ok,
                "service": "waguri",
                "telegram_state": state,
                "bot_ready": state == "running",
                "db": db_ok,
            },
            status_code=200 if db_ok else 503,
        )

    @app.get("/ready")
    async def ready() -> JSONResponse:
        db_ok = ping_storage()
        is_ready = db_ok and get_state() == "running"
        return JSONResponse({"ready": is_ready, "db": db_ok}, status_code=200 if is_ready else 503)

    @app.get("/api/status")
    async def api_status(authorization: str | None = Header(default=None)) -> JSONResponse:
        expected = f"Bearer {WEB_AUTH_TOKEN}" if WEB_AUTH_TOKEN else ""
        if not expected or not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="Unauthorized")
        return JSONResponse(
            {
                "telegram_state": get_state(),
                "stats": get_transfer_stats(OWNER_ID),
            },
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    return app
