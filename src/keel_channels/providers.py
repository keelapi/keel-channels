"""OpenAI adapters. The only code that talks to OpenAI.

Two dialects, both used before end to end:

* GPT-Live over SIP: a phone call reaches OpenAI through the customer's SIP
  trunk; OpenAI sends a signed webhook; the gateway accepts or hangs up with
  call control and handles tools on a server-side ("sideband") socket.
* Realtime over WebRTC: the browser's media goes straight to OpenAI; the
  gateway relays only the SDP offer/answer and handles tools on a sideband
  socket for that call.

Media never passes through the gateway. Fixed origins, no proxies from the
environment, no redirects.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Protocol

import httpx

LIVE_SESSION_ID = re.compile(r"live_[A-Za-z0-9_-]{1,128}\Z")
REALTIME_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,192}\Z")
CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,192}\Z")
MAX_SDP_BYTES = 64 * 1024
OPENAI = "https://api.openai.com"


class ProviderError(RuntimeError):
    """The provider did not do what was asked, or the outcome is unknown."""


class Connection(Protocol):
    def send(self, message: str) -> None: ...
    def recv(self, timeout: float | None = None) -> str | bytes: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class FunctionCall:
    call_id: str
    name: str
    arguments: str


def _ws_connect(url: str, headers: dict[str, str]) -> Connection:
    from websockets.sync.client import connect

    return connect(
        url, additional_headers=headers, proxy=None, open_timeout=8,
        close_timeout=3, max_size=262144, max_queue=16,
    )


def _check_call(item: Any) -> FunctionCall:
    if not isinstance(item, dict):
        raise ProviderError("provider_output_item_invalid")
    if not isinstance(item.get("call_id"), str) or not CALL_ID.fullmatch(item["call_id"]):
        raise ProviderError("provider_tool_call_id_invalid")
    if (
        not isinstance(item.get("name"), str)
        or not isinstance(item.get("arguments"), str)
        or len(item["arguments"].encode()) > 16000
    ):
        raise ProviderError("provider_tool_arguments_invalid")
    return FunctionCall(item["call_id"], item["name"], item["arguments"])


# ---------------------------------------------------------------- GPT-Live
class LiveSipProvider:
    """GPT-Live phone calls: accept, hang up, attach a sideband socket."""

    dialect = "live"

    def __init__(
        self,
        *,
        api_key: str,
        project_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
        connector: Callable[[str, dict[str, str]], Connection] | None = None,
    ):
        self._key = api_key
        self._project = project_id
        self._transport = transport
        self._connect = connector or _ws_connect

    def __repr__(self) -> str:
        return "LiveSipProvider()"

    def _headers(self) -> dict[str, str]:
        headers = {"Authorization": "Bearer " + self._key}
        if self._project:
            headers["OpenAI-Project"] = self._project
        return headers

    @staticmethod
    def session_id(value: Any) -> str:
        if not isinstance(value, str) or not LIVE_SESSION_ID.fullmatch(value):
            raise ProviderError("provider_session_id_invalid")
        return value

    def _control(self, session_id: str, operation: str, body: dict[str, Any] | None) -> None:
        url = f"{OPENAI}/v1/live/sessions/{self.session_id(session_id)}/{operation}"
        try:
            with httpx.Client(timeout=8, trust_env=False, follow_redirects=False,
                              transport=self._transport) as client:
                response = client.post(url, headers=self._headers(), json=body) if body is not None \
                    else client.post(url, headers=self._headers())
        except httpx.HTTPError:
            raise ProviderError("provider_control_outcome_unknown") from None
        if response.status_code != 200:
            raise ProviderError("provider_control_not_acknowledged")

    def accept(self, session_id: str, session_config: dict[str, Any]) -> None:
        self._control(session_id, "accept", {"session": session_config})

    def hangup(self, session_id: str) -> None:
        self._control(session_id, "hangup", None)

    def attach(self, session_id: str) -> Connection:
        try:
            return self._connect(
                f"wss://api.openai.com/v1/live/sessions/{self.session_id(session_id)}/attach",
                self._headers(),
            )
        except Exception:
            raise ProviderError("provider_sideband_unavailable") from None

    @staticmethod
    def session_config(*, model: str, backend_model: str, instructions: str, voice: str,
                       tools: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "type": "live",
            "model": model,
            "store": False,
            "instructions": instructions,
            "audio": {"output": {"voice": voice}},
            "delegation": {
                "type": "responses",
                "responses": {
                    "model": backend_model,
                    "instructions": instructions,
                    "tools": copy.deepcopy(tools),
                    "tool_choice": "auto",
                    "parallel_tool_calls": False,
                },
            },
        }

    @staticmethod
    def function_call(event: Any) -> FunctionCall | None:
        if not isinstance(event, dict) or event.get("type") != "response.event":
            return None
        inner = event.get("event")
        if not isinstance(inner, dict) or inner.get("type") != "response.output_item.done":
            return None
        item = inner.get("item")
        if isinstance(item, dict) and item.get("type") in ("message", "reasoning"):
            return None
        if not isinstance(item, dict) or item.get("type") != "function_call":
            # A provider-side tool would run outside Keel: refuse the whole call.
            raise ProviderError("provider_unexpected_tool")
        return _check_call(item)

    @staticmethod
    def started(event: Any) -> dict[str, Any] | None:
        if isinstance(event, dict) and event.get("type") == "session.started":
            return event.get("session") if isinstance(event.get("session"), dict) else {}
        return None

    @staticmethod
    def closed(event: Any) -> bool:
        return isinstance(event, dict) and event.get("type") == "session.closed"

    @staticmethod
    def tool_result_events(call_id: str, output: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"type": "response.item.create", "item": {
                "type": "function_call_output", "call_id": call_id,
                "output": json.dumps(output, separators=(",", ":")),
            }},
            {"type": "response.create"},
        ]

    @staticmethod
    def instruction_events(text: str) -> list[dict[str, Any]]:
        return [
            {"type": "response.item.create", "item": {
                "type": "message", "role": "developer", "content": text,
            }},
            {"type": "response.create"},
        ]


# ---------------------------------------------------------------- Realtime
class RealtimeProvider:
    """Realtime over WebRTC: create the call from the browser's offer, hang up, sideband."""

    dialect = "realtime"

    def __init__(
        self,
        *,
        api_key: str,
        transport: httpx.BaseTransport | None = None,
        connector: Callable[[str, dict[str, str]], Connection] | None = None,
    ):
        self._key = api_key
        self._transport = transport
        self._connect = connector or _ws_connect

    def __repr__(self) -> str:
        return "RealtimeProvider()"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self._key}

    def create_call(self, *, offer_sdp: str, session_config: dict[str, Any],
                    safety_identifier: str) -> tuple[str, str]:
        if not offer_sdp.lstrip().startswith("v=0") or len(offer_sdp.encode()) > MAX_SDP_BYTES:
            raise ProviderError("browser_offer_invalid")
        try:
            with httpx.Client(timeout=30, trust_env=False, follow_redirects=False,
                              transport=self._transport) as client:
                response = client.post(
                    f"{OPENAI}/v1/realtime/calls",
                    headers={**self._headers(), "OpenAI-Safety-Identifier": safety_identifier},
                    files={
                        "sdp": (None, offer_sdp, "application/sdp"),
                        "session": (None, json.dumps(session_config, separators=(",", ":")), "application/json"),
                    },
                )
        except httpx.HTTPError:
            raise ProviderError("provider_call_outcome_unknown") from None
        if response.status_code not in (200, 201):
            raise ProviderError(f"provider_call_refused_{response.status_code}")
        answer = response.text
        if not answer.lstrip().startswith("v=0") or len(response.content) > MAX_SDP_BYTES:
            raise ProviderError("provider_answer_invalid")
        if self._key.encode() in response.content:
            raise ProviderError("provider_answer_invalid")
        location = response.headers.get("location", "")
        call_id = location.rstrip("/").rsplit("/", 1)[-1] if "/v1/realtime/calls/" in location else ""
        if not REALTIME_CALL_ID.fullmatch(call_id):
            # Without the call id the gateway could not run tools or hang up: refuse.
            raise ProviderError("provider_call_id_missing")
        return call_id, answer

    def hangup(self, call_id: str) -> None:
        if not REALTIME_CALL_ID.fullmatch(call_id):
            raise ProviderError("provider_call_id_invalid")
        try:
            with httpx.Client(timeout=8, trust_env=False, follow_redirects=False,
                              transport=self._transport) as client:
                response = client.post(f"{OPENAI}/v1/realtime/calls/{call_id}/hangup", headers=self._headers())
        except httpx.HTTPError:
            raise ProviderError("provider_control_outcome_unknown") from None
        if response.status_code not in (200, 204):
            raise ProviderError("provider_control_not_acknowledged")

    def attach(self, call_id: str) -> Connection:
        if not REALTIME_CALL_ID.fullmatch(call_id):
            raise ProviderError("provider_call_id_invalid")
        try:
            return self._connect(f"wss://api.openai.com/v1/realtime?call_id={call_id}", self._headers())
        except Exception:
            raise ProviderError("provider_sideband_unavailable") from None

    @staticmethod
    def session_config(*, model: str, instructions: str, voice: str | None,
                       tools: list[dict[str, Any]], text_only: bool) -> dict[str, Any]:
        config: dict[str, Any] = {
            "type": "realtime",
            "model": model,
            "instructions": instructions,
            "output_modalities": ["text"] if text_only else ["audio"],
            "tools": copy.deepcopy(tools),
            "tool_choice": "auto",
            "max_output_tokens": 800,
        }
        if not text_only:
            config["audio"] = {"output": {"voice": voice}}
        return config

    @staticmethod
    def function_call(event: Any) -> FunctionCall | None:
        if not isinstance(event, dict) or event.get("type") != "response.output_item.done":
            return None
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") != "function_call":
            return None
        return _check_call(item)

    @staticmethod
    def started(event: Any) -> dict[str, Any] | None:
        return None  # no acknowledgement check on this dialect in slice 1

    @staticmethod
    def closed(event: Any) -> bool:
        return False  # the socket closing ends the call

    @staticmethod
    def tool_result_events(call_id: str, output: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": call_id,
                "output": json.dumps(output, separators=(",", ":")),
            }},
            {"type": "response.create"},
        ]

    @staticmethod
    def instruction_events(text: str) -> list[dict[str, Any]]:
        return [
            {"type": "conversation.item.create", "item": {
                "type": "message", "role": "system",
                "content": [{"type": "input_text", "text": text}],
            }},
            {"type": "response.create"},
        ]


def send_events(connection: Connection, events: list[dict[str, Any]]) -> None:
    for event in events:
        connection.send(json.dumps(event, separators=(",", ":")))
