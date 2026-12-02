"""Phone calls over SIP, answered by OpenAI GPT-Live.

The caller's audio goes carrier -> your SIP trunk -> OpenAI. This channel sees
only OpenAI's signed webhook and uses call control (accept / hang up) plus a
sideband socket for tools. It has no media ports.

Order for every incoming call:
  1. webhook signature checked (else 401, nothing opened);
  2. the line is found from the dialled SIP URI in your local routes file;
  3. the line must be ready (valid Keel key for this project) and have an
     opening line written;
  4. optional allowed-callers check (caller ID is a routing hint, never identity);
  5. a Keel session is opened. Keel refuses or cannot be reached -> hang up,
     never answer;
  6. only then is the call accepted;
  7. hang-up, time limit or error -> the Keel session is ended once.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Callable, Mapping

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .. import webhooks
from ..core import Gateway, Refused
from ..providers import LiveSipProvider, ProviderError
from .base import run_sideband

log = logging.getLogger("keel_channels")

WEBHOOK_PATH = "/webhooks/openai/live"
EVENT_ID = re.compile(r"evt_[A-Za-z0-9_-]{1,128}\Z")
MAX_BODY = 65536


def sip_uri(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 512 or any(c in value for c in "\r\n"):
        raise ValueError("sip_header_invalid")
    if not re.fullmatch(
        r"sips?:[A-Za-z0-9+_.~-]+@[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:;[A-Za-z0-9=._-]+)*", value
    ):
        raise ValueError("sip_header_invalid")
    return value


def sip_header_uri(value: Any) -> str:
    """The URI inside a From/To header value, with the tag removed.

    Some trunks place ``;transport=tls`` after the closing angle bracket; that one
    marker is folded into the URI so the comparison with your routes file is exact.
    Anything ambiguous is refused.
    """
    if (
        not isinstance(value, str) or len(value) > 512
        or any(ord(c) < 32 and c != "\t" or ord(c) == 127 for c in value)
    ):
        raise ValueError("sip_header_invalid")
    parts = re.split(r"[ \t]*;[ \t]*tag[ \t]*=[ \t]*", value.strip(), flags=re.I)
    if len(parts) > 2 or (len(parts) == 2 and not re.fullmatch(r"[A-Za-z0-9.!%*_+`'~-]{1,128}", parts[1])):
        raise ValueError("sip_header_invalid")
    uri = parts[0].strip()
    if "<" in uri or ">" in uri:
        match = re.fullmatch(
            r"[^<>,]{0,128}<([^<>]+)>([ \t]*;[ \t]*transport[ \t]*=[ \t]*tls)?", uri, flags=re.I
        )
        if not match:
            raise ValueError("sip_header_invalid")
        uri = match[1]
        if match[2]:
            if re.search(r";transport(?:=|;|$)", uri, flags=re.I):
                raise ValueError("sip_header_invalid")
            uri = sip_uri(uri) + ";transport=tls"
    return sip_uri(uri)


class PhoneSipChannel:
    kind = "phone_sip"

    def __init__(
        self,
        gateway: Gateway,
        env: Mapping[str, str],
        *,
        provider: LiveSipProvider | None = None,
        start_workers: bool = True,
        clock: Callable[[], float] = time.time,
    ):
        self.gateway = gateway
        self.secret = env.get("OPENAI_WEBHOOK_SECRET", "")
        api_key = env.get("OPENAI_API_KEY", "")
        self.provider = provider or (
            LiveSipProvider(api_key=api_key, project_id=env.get("OPENAI_PROJECT_ID") or None)
            if api_key else None
        )
        self.start_workers = start_workers
        self.clock = clock
        self._lock = threading.Lock()
        self._calls: dict[str, str] = {}  # provider session id -> state, for webhook redelivery
        self.workers: dict[str, threading.Thread] = {}
        self.lines = [r.line for r in gateway.lines.values() if r.line.kind == "phone_sip"]

    def routes(self) -> list[Route]:
        return [Route(WEBHOOK_PATH, self.endpoint, methods=["POST"])] if self.lines else []

    async def endpoint(self, request: Request) -> JSONResponse:
        raw = await request.body()
        from starlette.concurrency import run_in_threadpool

        status, body = await run_in_threadpool(self.handle, raw, dict(request.headers))
        return JSONResponse(body, status_code=status)

    # ------------------------------------------------------------------
    def handle(self, raw: bytes, headers: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
        if not webhooks.secret_is_valid(self.secret) or self.provider is None:
            return 503, {"error": "phone_not_configured"}
        if not 0 < len(raw) <= MAX_BODY or not webhooks.verify(
            raw, headers, secret=self.secret, now=self.clock()
        ):
            return 401, {"error": "signature_invalid"}
        try:
            event = json.loads(raw)
            session_id, from_uri, to_uri = self._parse(event)
        except (ValueError, ProviderError) as exc:
            return 400, {"error": str(exc) or "event_invalid"}

        with self._lock:
            prior = self._calls.get(session_id)
            if prior is not None:
                return 200, {"received": True, "state": prior}  # OpenAI redelivered the webhook
            self._calls[session_id] = "starting"
        state = self._answer(session_id, from_uri, to_uri)
        with self._lock:
            self._calls[session_id] = state
            if len(self._calls) > 4096:
                for key in list(self._calls)[:1024]:
                    self._calls.pop(key, None)
        return 200, {"received": True, "state": state}

    def _parse(self, event: Any) -> tuple[str, str, str]:
        if not isinstance(event, dict) or event.get("type") not in ("live.call.incoming", "live.transport.incoming"):
            raise ValueError("event_type_unsupported")
        if not isinstance(event.get("id"), str) or not EVENT_ID.fullmatch(event["id"]):
            raise ValueError("event_id_invalid")
        data = event.get("data")
        if not isinstance(data, dict) or (event["type"] == "live.transport.incoming" and data.get("type") != "sip"):
            raise ValueError("sip_event_required")
        session_id = LiveSipProvider.session_id(data.get("session_id"))
        values = data.get("sip_headers")
        if not isinstance(values, list) or not 1 <= len(values) <= 64:
            raise ValueError("sip_headers_invalid")
        routing: dict[str, str] = {}
        for item in values:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("value"), str):
                raise ValueError("sip_headers_invalid")
            name = item["name"].lower()
            if name in ("from", "to"):
                if name in routing:
                    raise ValueError("sip_headers_ambiguous")
                routing[name] = sip_header_uri(item["value"])
        if set(routing) != {"from", "to"}:
            raise ValueError("sip_headers_invalid")
        return session_id, routing["from"], routing["to"]

    def _hangup(self, session_id: str) -> None:
        try:
            self.provider.hangup(session_id)  # type: ignore[union-attr]
        except ProviderError:
            log.warning("hangup_not_acknowledged")

    def _answer(self, session_id: str, from_uri: str, to_uri: str) -> str:
        line = next((l for l in self.lines if to_uri in l.to_uris), None)
        if line is None:
            self._hangup(session_id)
            return "refused_destination_unknown"
        if line.allowed_callers is not None:
            caller = from_uri.split(":", 1)[1].split("@", 1)[0]
            if caller not in line.allowed_callers:
                self.gateway.record("refused_caller_not_allowed", line.line_id)
                self._hangup(session_id)
                return "refused_caller_not_allowed"
        # The call is a Keel session first: no active session, no answer.
        try:
            conversation = self.gateway.open_conversation(line.line_id, transport="sip")
        except Refused as exc:
            self._hangup(session_id)
            return "refused_" + exc.code
        tools = [t.definition() for t in line.tools]
        session_config = LiveSipProvider.session_config(
            model=line.model, backend_model=line.backend_model or "", instructions=line.instructions,
            voice=line.voice or "", tools=tools,
        )
        try:
            self.provider.accept(session_id, session_config)  # type: ignore[union-attr]
        except ProviderError:
            self._hangup(session_id)
            conversation.end(failed=True, cause="accept_failed")
            return "accept_failed"
        conversation.hangup = lambda cause: self._hangup(session_id)
        try:
            connection = self.provider.attach(session_id)  # type: ignore[union-attr]
        except ProviderError:
            # Without the sideband the gateway cannot run tools or watch the call: end it.
            self._hangup(session_id)
            conversation.end(failed=True, cause="sideband_unavailable")
            return "sideband_unavailable"
        kwargs = dict(
            opening_line=line.opening_line,
            expected_tools=[t["name"] for t in tools],
            expected_model=line.model,
        )
        if self.start_workers:
            thread = threading.Thread(
                target=run_sideband, args=(conversation, connection, self.provider), kwargs=kwargs, daemon=True
            )
            self.workers[conversation.id] = thread
            thread.start()
        else:  # tests drive the loop themselves
            self.workers[conversation.id] = (conversation, connection, kwargs)  # type: ignore[assignment]
        return "answered"
