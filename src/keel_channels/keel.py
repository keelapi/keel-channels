"""The only code that talks to Keel.

It sends Keel what Keel needs to decide (who is acting, which action, which
tool with which arguments) and nothing spoken: no audio, transcript, caller
number, provider key or webhook secret ever goes in a request built here.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from . import __version__

USER_AGENT = f"keel-channels/{__version__}"
# Keel owns the action identity of a managed MCP call; it accepts only this value.
MANAGED_MCP_REQUESTED_ACTION = "mcp.tool.call"


class KeelError(RuntimeError):
    """Keel answered with an HTTP error."""

    def __init__(self, status: int, body: Any):
        super().__init__(f"Keel answered HTTP {status}")
        self.status = status
        self.body = body


class KeelUnreachable(RuntimeError):
    """No answer from Keel. ``sent`` says whether the request may have arrived."""

    def __init__(self, sent: bool):
        super().__init__("Keel could not be reached")
        self.sent = sent


@dataclass(frozen=True)
class ToolOutcome:
    """What happened to one tool call, in the terms the gateway acts on.

    kind:
      done          Keel allowed it and the tool server answered.
      tool_error    Keel allowed it and the tool server answered with an error.
      review        Keel is holding it for a person; nothing was sent to the tool.
      denied        Keel refused it; nothing was sent to the tool.
      not_done      It was not sent to the tool (Keel said so, or never got it).
      unknown       It may or may not have run. Never retried automatically.
      unauthorized  The line's Keel key was refused (revoked or wrong). Fail closed.
    """

    kind: str
    result: Any = None
    permit_id: str | None = None
    reason_code: str | None = None


def _decision(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    for candidate in (body.get("decision"), body.get("permit"), error.get("details"), body):
        if isinstance(candidate, str):
            return candidate.lower()
        if isinstance(candidate, dict) and isinstance(candidate.get("decision"), str):
            return candidate["decision"].lower()
    return None


def _reason_code(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    decision = body.get("decision")
    if isinstance(decision, dict) and isinstance(decision.get("reason_code"), str):
        return decision["reason_code"]
    error = body.get("error")
    if isinstance(error, dict) and isinstance(error.get("code"), str):
        return error["code"]
    return None


def _no_dispatch(body: Any) -> bool:
    return (
        isinstance(body, dict)
        and body.get("dispatch_attempted") is False
        and body.get("execution_performed") is False
    )


def _jsonrpc_success(body: Any) -> bool:
    return (
        isinstance(body, dict)
        and "jsonrpc" in body
        and isinstance(body.get("result"), dict)
        and "error" not in body
    )


def tool_result_value(body: dict[str, Any]) -> Any:
    """The part of a tool's MCP result the model may see."""
    result = body["result"]
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    texts = [
        c.get("text") for c in result.get("content") or []
        if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)
    ]
    return "\n".join(texts)[:8000]


def classify_call(status: int, body: Any) -> ToolOutcome:
    """Turn one ``:call`` answer into a ToolOutcome. Unclear means not done or unknown."""
    if status == 200:
        if _jsonrpc_success(body):
            if body["result"].get("isError") is True:
                return ToolOutcome("tool_error", result=tool_result_value(body))
            return ToolOutcome("done", result=tool_result_value(body))
        if isinstance(body, dict) and "jsonrpc" in body and "error" in body:
            err = body["error"]
            message = err.get("message") if isinstance(err, dict) else None
            return ToolOutcome("tool_error", result=str(message or "tool error")[:500])
        # A 200 we do not recognise: something may have run.
        return ToolOutcome("unknown")
    if status == 401:
        return ToolOutcome("unauthorized", reason_code=_reason_code(body))
    decision = _decision(body)
    permit_id = body.get("permit_id") if isinstance(body, dict) else None
    if (
        status == 403
        and isinstance(body, dict)
        and body.get("permit_lifecycle_required") is True
        and isinstance(permit_id, str)
        and decision in ("review", "challenge")
        and _no_dispatch(body)
    ):
        return ToolOutcome("review", permit_id=permit_id, reason_code=_reason_code(body))
    if 400 <= status < 500 and (_no_dispatch(body) or status in (400, 404, 422)):
        kind = "denied" if decision in ("deny", "denied") or status == 403 else "not_done"
        return ToolOutcome(kind, reason_code=_reason_code(body))
    if status >= 500 and _no_dispatch(body):
        return ToolOutcome("not_done", reason_code=_reason_code(body))
    return ToolOutcome("unknown", reason_code=_reason_code(body))


class KeelClient:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout_seconds: float = 30,
        transport: httpx.BaseTransport | None = None,
    ):
        if not api_key:
            raise ValueError("a Keel key is required")
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._timeout = timeout_seconds
        self._transport = transport

    def __repr__(self) -> str:  # never print the key
        return f"KeelClient({self._base!r})"

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        request_headers = {
            "Authorization": f"Bearer {self._key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            # Freshness: Keel refuses client-key writes without these.
            "X-Keel-Timestamp": str(int(time.time())),
            "X-Keel-Nonce": uuid.uuid4().hex,
        }
        if headers:
            request_headers.update(headers)
        try:
            with httpx.Client(
                timeout=timeout or self._timeout,
                follow_redirects=False,  # a redirect must never carry the key elsewhere
                trust_env=False,
                transport=self._transport,
            ) as client:
                response = client.request(method, self._base + path, json=body, headers=request_headers)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise KeelUnreachable(sent=False) from None
        except httpx.HTTPError:
            raise KeelUnreachable(sent=True) from None
        try:
            parsed = response.json() if response.content else None
        except ValueError:
            parsed = None
        return response.status_code, parsed

    def _ok(self, method: str, path: str, **kw: Any) -> Any:
        status, body = self._request(method, path, **kw)
        if not 200 <= status < 300:
            raise KeelError(status, body)
        return body

    # -- identity ---------------------------------------------------------
    def whoami(self) -> dict[str, Any]:
        body = self._ok("GET", "/v1/identity/whoami")
        if not isinstance(body, dict):
            raise KeelError(502, None)
        return body

    # -- sessions ---------------------------------------------------------
    def open_session(self, body: dict[str, Any]) -> dict[str, Any]:
        result = self._ok("POST", "/v1/sessions", body=body)
        if not isinstance(result, dict):
            raise KeelError(502, None)
        return result

    def end_session(self, session_id: str, *, failed: bool, metadata: dict[str, Any]) -> Any:
        return self._ok(
            "POST", f"/v1/sessions/{session_id}/end",
            body={"usage_metrics": [], "metadata": metadata, "failed": failed},
        )

    def get_session(self, session_id: str) -> Any:
        return self._ok("GET", f"/v1/sessions/{session_id}")

    def get_permit(self, permit_id: str) -> Any:
        return self._ok("GET", f"/v1/permits/{permit_id}")

    # -- tools ------------------------------------------------------------
    def mcp_call(
        self,
        *,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        idempotency_key: str,
        session_id: str,
        metadata: dict[str, Any],
        timeout: float,
    ) -> ToolOutcome:
        try:
            status, body = self._request(
                "POST",
                f"/v1/mcp/servers/{server}/tools/{tool}:call",
                body={
                    "arguments": arguments,
                    "requested_action": MANAGED_MCP_REQUESTED_ACTION,
                    "challenge_required": False,
                    "metadata": metadata,
                    "idempotency_key": idempotency_key,
                },
                headers={"X-Keel-Session-Id": session_id},
                timeout=timeout,
            )
        except KeelUnreachable as exc:
            return ToolOutcome("unknown" if exc.sent else "not_done", reason_code="keel_unreachable")
        return classify_call(status, body)
