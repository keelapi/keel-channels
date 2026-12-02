"""Shared broker for the browser channels (browser voice and typed chat).

The browser sends its WebRTC offer here. The gateway opens the Keel session
first, then creates the OpenAI Realtime call with its own OpenAI key and returns
only the SDP answer. The browser never sees a provider key or a Keel key, and
media flows browser <-> OpenAI directly. Tools run on the gateway's sideband
socket for that call, never in the browser.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from typing import Any, Mapping

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..config import Line
from ..core import Conversation, Gateway, Refused
from ..providers import ProviderError, RealtimeProvider
from .base import run_sideband

MAX_OFFER = 64 * 1024


class WebRtcChannel:
    """One instance per kind ("browser_voice" or "chat")."""

    kind = ""
    text_only = False

    def __init__(
        self,
        gateway: Gateway,
        env: Mapping[str, str],
        *,
        provider: RealtimeProvider | None = None,
        start_workers: bool = True,
    ):
        self.gateway = gateway
        api_key = env.get("OPENAI_API_KEY", "")
        self.provider = provider or (RealtimeProvider(api_key=api_key) if api_key else None)
        self.page_token = env.get("KEEL_CHANNELS_PAGE_TOKEN", "")
        self.start_workers = start_workers
        self._lock = threading.Lock()
        self._open: dict[str, tuple[Conversation, str, str]] = {}  # cid -> (conv, call id, end token digest)
        self.workers: dict[str, Any] = {}
        self.lines = {r.line.line_id: r.line for r in gateway.lines.values() if r.line.kind == self.kind}

    def routes(self) -> list[Route]:
        if not self.lines:
            return []
        prefix = "/" + self.kind.replace("_", "-")
        return [
            Route(prefix + "/{line_id}/session", self.start_endpoint, methods=["POST"]),
            Route(prefix + "/{line_id}/end", self.end_endpoint, methods=["POST"]),
        ]

    # -- access ------------------------------------------------------------
    def _allowed(self, line: Line, headers: Mapping[str, str]) -> str | None:
        if line.access == "public":
            return None
        if len(self.page_token) < 16:
            return "page_token_not_set"
        given = headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), ("Bearer " + self.page_token).encode()):
            return "page_token_required"
        return None

    # -- start -------------------------------------------------------------
    async def start_endpoint(self, request: Request) -> Response:
        offer = (await request.body())[: MAX_OFFER + 1]
        status, payload, headers = await run_in_threadpool(
            self.start, request.path_params["line_id"], offer, dict(request.headers)
        )
        if status == 201:
            return Response(payload, status_code=201, media_type="application/sdp", headers=headers)
        return JSONResponse(payload, status_code=status)

    def start(self, line_id: str, offer: bytes, headers: Mapping[str, str]) -> tuple[int, Any, dict[str, str]]:
        line = self.lines.get(line_id)
        if line is None:
            return 404, {"error": "line_unknown"}, {}
        denied = self._allowed(line, {k.lower(): v for k, v in headers.items()})
        if denied:
            return (503 if denied == "page_token_not_set" else 401), {"error": denied}, {}
        if self.provider is None:
            return 503, {"error": "openai_key_not_set"}, {}
        if len(offer) > MAX_OFFER:
            return 413, {"error": "offer_too_large"}, {}
        try:
            offer_sdp = offer.decode("utf-8")
        except UnicodeDecodeError:
            return 400, {"error": "offer_invalid"}, {}
        if not offer_sdp.lstrip().startswith("v=0"):
            return 400, {"error": "offer_invalid"}, {}
        # Keel first: no active Keel session, no provider session.
        try:
            conversation = self.gateway.open_conversation(line_id, transport="webrtc")
        except Refused as exc:
            return 403, {"error": "refused", "code": exc.code}, {}
        session_config = RealtimeProvider.session_config(
            model=line.model, instructions=line.instructions, voice=line.voice,
            tools=[t.definition() for t in line.tools], text_only=self.text_only,
        )
        try:
            call_id, answer = self.provider.create_call(
                offer_sdp=offer_sdp, session_config=session_config,
                safety_identifier=hashlib.sha256(conversation.id.encode()).hexdigest(),
            )
        except ProviderError as exc:
            conversation.end(failed=True, cause="provider_call_failed")
            return 502, {"error": str(exc)}, {}
        conversation.hangup = lambda cause: self._hangup(call_id)
        try:
            connection = self.provider.attach(call_id)
        except ProviderError:
            # Without the sideband no tool could be governed or limit enforced: end it.
            self._hangup(call_id)
            conversation.end(failed=True, cause="sideband_unavailable")
            return 502, {"error": "sideband_unavailable"}, {}
        end_token = secrets.token_urlsafe(24)
        with self._lock:
            self._open[conversation.id] = (
                conversation, call_id, hashlib.sha256(end_token.encode()).hexdigest()
            )
        kwargs = dict(opening_line=line.opening_line)
        if self.start_workers:
            thread = threading.Thread(target=self._run, args=(conversation, connection, kwargs), daemon=True)
            self.workers[conversation.id] = thread
            thread.start()
        else:
            self.workers[conversation.id] = (conversation, connection, kwargs)
        return 201, answer, {
            "X-Conversation-Id": conversation.id,
            "X-Conversation-End-Token": end_token,
            "Cache-Control": "no-store",
        }

    def _run(self, conversation: Conversation, connection: Any, kwargs: dict[str, Any]) -> None:
        try:
            run_sideband(conversation, connection, self.provider, **kwargs)
        finally:
            with self._lock:
                self._open.pop(conversation.id, None)

    def _hangup(self, call_id: str) -> None:
        try:
            self.provider.hangup(call_id)  # type: ignore[union-attr]
        except ProviderError:
            pass

    # -- end ---------------------------------------------------------------
    async def end_endpoint(self, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            body = None
        status, payload = await run_in_threadpool(self.end, request.path_params["line_id"], body)
        return JSONResponse(payload, status_code=status)

    def end(self, line_id: str, body: Any) -> tuple[int, dict[str, Any]]:
        if not isinstance(body, dict) or not isinstance(body.get("conversation_id"), str) \
                or not isinstance(body.get("end_token"), str):
            return 400, {"error": "conversation_id_and_end_token_required"}
        with self._lock:
            entry = self._open.get(body["conversation_id"])
        if entry is None or entry[0].line.line_id != line_id:
            return 404, {"error": "conversation_unknown"}
        conversation, call_id, digest = entry
        if not hmac.compare_digest(digest, hashlib.sha256(body["end_token"].encode()).hexdigest()):
            return 403, {"error": "end_token_invalid"}
        self._hangup(call_id)
        state = conversation.end(failed=False, cause="ended_by_person")
        return 200, {"ended": True, "keel_session": state}

    def public_lines(self) -> list[dict[str, Any]]:
        return [
            {"line_id": l.line_id, "kind": l.kind, "access": l.access}
            for l in self.lines.values()
        ]
