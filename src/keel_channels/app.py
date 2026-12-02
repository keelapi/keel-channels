"""The HTTP app: /health, the channel routes, and a small default page."""

from __future__ import annotations

import logging
import threading
from importlib import resources
from typing import Any, Mapping
from urllib.parse import urlsplit

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .channels import BrowserVoiceChannel, ChatChannel, PhoneSipChannel
from .core import Gateway

log = logging.getLogger("keel_channels")
KEEP_AWAKE_SECONDS = 20


def keep_awake(gateway: Gateway, origin: str, stop: threading.Event,
               interval: float = KEEP_AWAKE_SECONDS, client: Any = None) -> None:
    """While any conversation is open, request our own /health.

    Hosts that suspend idle machines (Fly) cannot see a phone call's traffic,
    because the audio never touches this server. This keeps the machine awake
    only while a conversation is open.
    """
    parts = urlsplit(origin)
    if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/"):
        log.warning("keep_awake_disabled origin_invalid")
        return
    url = origin.rstrip("/") + "/health"
    while not stop.wait(interval):
        if gateway.active_count() == 0:
            continue
        try:
            (client or httpx).get(url, timeout=5, follow_redirects=False)
        except Exception:
            pass


def build_app(
    gateway: Gateway,
    env: Mapping[str, str],
    *,
    phone: PhoneSipChannel | None = None,
    browser: BrowserVoiceChannel | None = None,
    chat: ChatChannel | None = None,
) -> Starlette:
    phone = phone or PhoneSipChannel(gateway, env)
    browser = browser or BrowserVoiceChannel(gateway, env)
    chat = chat or ChatChannel(gateway, env)

    def health(request: Request) -> JSONResponse:
        # 200 even in setup mode: the process is healthy; "status" says whether it serves.
        return JSONResponse(gateway.health(), headers={"Cache-Control": "no-store"})

    def lines(request: Request) -> JSONResponse:
        return JSONResponse({"lines": browser.public_lines() + chat.public_lines()})

    def page(request: Request) -> HTMLResponse:
        html = resources.files("keel_channels").joinpath("static/index.html").read_text(encoding="utf-8")
        return HTMLResponse(html, headers={
            "Content-Security-Policy": (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "connect-src 'self'; media-src 'self' blob:; frame-ancestors 'none'"
            ),
            "Referrer-Policy": "no-referrer",
        })

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/lines", lines, methods=["GET"]),
        *phone.routes(),
        *browser.routes(),
        *chat.routes(),
    ]
    if browser.lines or chat.lines:
        routes.append(Route("/", page, methods=["GET"]))
    app = Starlette(routes=routes)
    app.state.gateway = gateway
    app.state.channels = {"phone_sip": phone, "browser_voice": browser, "chat": chat}
    return app
