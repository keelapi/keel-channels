"""Fakes for Keel and OpenAI. No network; everything is recorded in one ordered log."""

from __future__ import annotations

import json
import queue
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from keel_channels import webhooks

PROJECT = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT = "22222222-2222-4222-8222-222222222222"
KEEL_KEY = "keel_sk_" + "k" * 40
OPENAI_KEY = "sk-test-" + "o" * 40
WEBHOOK_SECRET = "whsec_" + "c2VjcmV0LXNlY3JldC1zZWNyZXQtc2VjcmV0IQ=="
PAGE_TOKEN = "page-token-" + "p" * 20
TO_URI = "sip:+15550100@sip.example.net"
CALLER = "+15550123"


@dataclass
class Log:
    entries: list[tuple[str, Any]] = field(default_factory=list)

    def add(self, kind: str, detail: Any = None) -> None:
        self.entries.append((kind, detail))

    def kinds(self) -> list[str]:
        return [k for k, _ in self.entries]

    def index(self, kind: str) -> int:
        return self.kinds().index(kind)


class FakeKeel:
    """A programmable Keel API behind httpx.MockTransport."""

    def __init__(self, log: Log):
        self.log = log
        self.requests: list[dict[str, Any]] = []
        self.whoami_status = 200
        self.whoami_project = PROJECT
        self.session_status = 200
        self.session_body: dict[str, Any] | None = None
        self.unreachable = False
        self.timeout_paths: set[str] = set()
        self.end_status = 200
        # tool name -> list of (status, body) answers, used in order (last one repeats)
        self.tool_answers: dict[str, list[tuple[int, Any]]] = {}
        self.permits: dict[str, dict[str, Any]] = {}
        self.sessions_opened = 0
        self.ended: list[tuple[str, dict[str, Any]]] = []
        self.dispatched: list[tuple[str, str]] = []  # (tool, idempotency key) actually sent to the tool server

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        record = {
            "method": request.method, "path": path, "headers": dict(request.headers),
            "json": body, "raw": request.content.decode(),
        }
        self.requests.append(record)
        if self.unreachable:
            raise httpx.ConnectError("unreachable", request=request)
        if path in self.timeout_paths:
            raise httpx.ReadTimeout("timeout", request=request)
        if path == "/v1/identity/whoami":
            self.log.add("keel.whoami")
            if self.whoami_status != 200:
                return httpx.Response(self.whoami_status, json={"error": {"code": "invalid_api_key"}})
            return httpx.Response(200, json={
                "verified": True, "identity_state": "verified_agent",
                "agent_principal_id": "agent-1", "agent_name": "Support line",
                "project_id": self.whoami_project,
            })
        if path == "/v1/sessions" and request.method == "POST":
            self.log.add("keel.open_session", body)
            if self.session_status != 200:
                return httpx.Response(self.session_status, json={"error": {"code": "policy_denied"}, "decision": "deny"})
            self.sessions_opened += 1
            sid = self.session_body or {"session_id": f"sess_{uuid.uuid4().hex[:12]}", "status": "active"}
            return httpx.Response(200, json=sid)
        if path.startswith("/v1/sessions/") and path.endswith("/end"):
            sid = path.split("/")[3]
            self.log.add("keel.end_session", sid)
            self.ended.append((sid, body))
            return httpx.Response(self.end_status, json={"session_id": sid, "status": "ended"})
        if path.startswith("/v1/sessions/") and request.method == "GET":
            return httpx.Response(200, json={"status": "active"})
        if path.startswith("/v1/permits/"):
            pid = path.rsplit("/", 1)[-1]
            self.log.add("keel.get_permit", pid)
            permit = self.permits.get(pid)
            if permit is None:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            return httpx.Response(200, json=permit)
        if path.startswith("/v1/mcp/servers/") and path.endswith(":call"):
            tool = path.rsplit("/", 1)[-1][: -len(":call")]
            self.log.add("keel.mcp_call", tool)
            answers = self.tool_answers.get(tool) or [(200, ok_result({"ok": True}))]
            status, answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if status == 200 and isinstance(answer, dict) and "jsonrpc" in answer:
                self.dispatched.append((tool, body["idempotency_key"]))
            return httpx.Response(status, json=answer)
        return httpx.Response(404, json={"error": {"code": "unknown_route"}})

    def mcp_requests(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"].endswith(":call")]


def ok_result(structured: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": structured, "content": []}}


def review_answer(permit_id: str) -> dict[str, Any]:
    return {
        "error": {"code": "approval_required", "message": "held"},
        "decision": {"decision": "review", "reason_code": "approval_required"},
        "permit_lifecycle_required": True, "execution_performed": False,
        "dispatch_attempted": False, "upstream_called": False,
        "record": {}, "permit": {"present": True}, "permit_id": permit_id,
        "permit_ref": "permit:" + permit_id, "status": "pending",
    }


def deny_answer() -> dict[str, Any]:
    return {
        "error": {"code": "policy_denied"}, "decision": {"decision": "deny", "reason_code": "policy_denied"},
        "permit_lifecycle_required": False, "execution_performed": False,
        "dispatch_attempted": False, "upstream_called": False, "record": {}, "permit": {"present": False},
    }


class FakeOpenAI:
    """OpenAI call control and Realtime calls behind httpx.MockTransport."""

    def __init__(self, log: Log):
        self.log = log
        self.requests: list[dict[str, Any]] = []
        self.accept_status = 200
        self.create_status = 201
        self.call_id = "rtc_abc123"

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append({"path": path, "headers": dict(request.headers), "raw": request.content.decode(errors="replace")})
        if path.startswith("/v1/live/sessions/") and path.endswith("/accept"):
            self.log.add("openai.accept", json.loads(request.content))
            return httpx.Response(self.accept_status)
        if path.startswith("/v1/live/sessions/") and path.endswith("/hangup"):
            self.log.add("openai.hangup", path.split("/")[4])
            return httpx.Response(200)
        if path == "/v1/realtime/calls":
            self.log.add("openai.create_call", request.content.decode(errors="replace"))
            if self.create_status != 201:
                return httpx.Response(self.create_status, json={"error": "nope"})
            return httpx.Response(201, text="v=0\r\no=- answer\r\n",
                                  headers={"content-type": "application/sdp", "location": f"/v1/realtime/calls/{self.call_id}"})
        if path.startswith("/v1/realtime/calls/") and path.endswith("/hangup"):
            self.log.add("openai.hangup", path.split("/")[4])
            return httpx.Response(200)
        return httpx.Response(404)


class FakeSocket:
    """A sideband socket. Tests push provider events in and read what the gateway sent."""

    def __init__(self, log: Log):
        self.log = log
        self.inbox: "queue.Queue[Any]" = queue.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def push(self, event: dict[str, Any]) -> None:
        self.inbox.put(json.dumps(event))

    def hang_up(self) -> None:
        self.inbox.put(ConnectionError("closed"))

    def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    def recv(self, timeout: float | None = None) -> str:
        try:
            item = self.inbox.get(timeout=min(timeout or 0.01, 0.01))
        except queue.Empty:
            raise TimeoutError() from None
        if isinstance(item, Exception):
            raise item
        return item

    def close(self) -> None:
        self.closed = True
        self.log.add("socket.close")

    def outputs(self) -> list[dict[str, Any]]:
        out = []
        for event in self.sent:
            item = event.get("item") or {}
            if item.get("type") == "function_call_output":
                out.append(json.loads(item["output"]))
        return out

    def instructions(self) -> list[str]:
        texts = []
        for event in self.sent:
            item = event.get("item") or {}
            if item.get("type") == "message":
                content = item.get("content")
                texts.append(content if isinstance(content, str) else content[0]["text"])
        return texts


def connector(log: Log, sockets: list[FakeSocket]) -> Callable[[str, dict[str, str]], FakeSocket]:
    def connect(url: str, headers: dict[str, str]) -> FakeSocket:
        log.add("openai.attach", url)
        sock = FakeSocket(log)
        sockets.append(sock)
        return sock

    return connect


def write_config(tmp: Path, *, lines: list[dict[str, Any]], routes: dict[str, Any] | None = None) -> Path:
    (tmp / "instructions").mkdir(exist_ok=True)
    (tmp / "instructions" / "agent.md").write_text("Help the person. Use tools only as described.")
    config = {
        "version": "keel.channels_config.v1",
        "keel_api_url": "https://keel.test",
        "project_id": PROJECT,
        "lines": lines,
    }
    if routes is not None:
        (tmp / "routes.json").write_text(json.dumps({"version": "keel.channels_phone_routes.v1", "lines": routes}))
        config["phone_routes_file"] = "routes.json"
    path = tmp / "gateway-config.json"
    path.write_text(json.dumps(config))
    return path


TOOLS = [
    {"server": "github", "tool": "list_issues", "description": "List issues.",
     "parameters": {"type": "object", "properties": {"repo": {"type": "string"}}}},
    {"server": "github", "tool": "create_issue", "description": "Open an issue.",
     "parameters": {"type": "object", "properties": {"title": {"type": "string"}}}},
]


def phone_line(**over: Any) -> dict[str, Any]:
    line = {
        "line_id": "support-phone", "kind": "phone_sip", "provider": "openai_live_sip",
        "model": "gpt-live-1", "backend_model": "gpt-backend", "voice": "marin",
        "agent_key_secret": "KEEL_LINE_PHONE_KEY", "instructions_file": "instructions/agent.md",
        "opening_line": "Hello, this is an AI assistant.", "tools": TOOLS,
        "session_budget_micros": 2500000,
    }
    line.update(over)
    return {k: v for k, v in line.items() if v is not None}


def web_line(kind: str = "browser_voice", **over: Any) -> dict[str, Any]:
    line = {
        "line_id": "web-voice" if kind == "browser_voice" else "web-chat", "kind": kind,
        "provider": "openai_realtime_webrtc", "model": "gpt-realtime",
        "agent_key_secret": "KEEL_LINE_WEB_KEY", "instructions_file": "instructions/agent.md",
        "access": "page_token", "tools": TOOLS, "session_budget_micros": 1000000,
    }
    if kind == "browser_voice":
        line["voice"] = "marin"
    line.update(over)
    return {k: v for k, v in line.items() if v is not None}


def env(**over: str) -> dict[str, str]:
    base = {
        "KEEL_LINE_PHONE_KEY": KEEL_KEY, "KEEL_LINE_WEB_KEY": KEEL_KEY,
        "OPENAI_API_KEY": OPENAI_KEY, "OPENAI_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "KEEL_CHANNELS_PAGE_TOKEN": PAGE_TOKEN,
    }
    base.update(over)
    return {k: v for k, v in base.items() if v}


def incoming_call(session_id: str = "live_call1", *, to: str = TO_URI, caller: str = CALLER,
                  secret: str = WEBHOOK_SECRET, signed: bool = True, now: float | None = None) -> tuple[bytes, dict[str, str]]:
    ts = int(now if now is not None else time.time())
    event = {
        "id": "evt_" + uuid.uuid4().hex, "type": "live.call.incoming", "created_at": ts,
        "data": {"session_id": session_id, "sip_headers": [
            {"name": "From", "value": f'"Caller" <sip:{caller}@carrier.example>;tag=abc'},
            {"name": "To", "value": f"<{to}>"},
        ]},
    }
    raw = json.dumps(event).encode()
    headers = {"webhook-id": "wh_" + uuid.uuid4().hex, "webhook-timestamp": str(ts), "content-type": "application/json"}
    if signed:
        headers["webhook-signature"] = webhooks.sign(raw, secret=secret, webhook_id=headers["webhook-id"], timestamp=ts)
    return raw, headers


def live_started(model: str = "gpt-live-1", tools: tuple[str, ...] = ("list_issues", "create_issue")) -> dict[str, Any]:
    return {"type": "session.started", "session": {
        "id": "live_call1", "model": model,
        "delegation": {"type": "responses", "responses": {"tools": [{"type": "function", "name": n} for n in tools]}},
    }}


def live_tool_call(name: str, arguments: dict[str, Any] | str, call_id: str = "call_1") -> dict[str, Any]:
    args = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return {"type": "response.event", "event": {"type": "response.output_item.done", "item": {
        "type": "function_call", "call_id": call_id, "name": name, "arguments": args}}}


def realtime_tool_call(name: str, arguments: dict[str, Any], call_id: str = "call_1") -> dict[str, Any]:
    return {"type": "response.output_item.done", "item": {
        "type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(arguments)}}
