"""A stand-in for the Keel API, for the container smoke test only.

Standard library only, so it runs inside the keel-channels image itself.
Answers whoami, session open/end and permit reads; refuses tool calls. Keeps
a log of what it was asked (paths and header presence, never key values) at
GET /_log so the smoke test can check the order of calls.
"""

from __future__ import annotations

import json
import os
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROJECT = os.environ["FAKE_KEEL_PROJECT_ID"]
LOG: list[dict] = []


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _record(self, body: object = None) -> None:
        LOG.append({
            "method": self.command,
            "path": self.path,
            "bearer": self.headers.get("authorization", "").startswith("Bearer "),
            "fresh": bool(self.headers.get("x-keel-timestamp") and self.headers.get("x-keel-nonce")),
            "failed": body.get("failed") if isinstance(body, dict) else None,
        })

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/_log":
            return self._send(200, LOG)
        if self.path == "/_ready":
            return self._send(200, {"ok": True})
        self._record()
        if self.path == "/v1/identity/whoami":
            return self._send(200, {"verified": True, "agent_principal_id": "agent_" + uuid.uuid4().hex[:8],
                                    "agent_name": "Smoke test agent", "project_id": PROJECT})
        if self.path.startswith("/v1/permits/"):
            return self._send(404, {"error": {"code": "not_found"}})
        return self._send(404, {"error": {"code": "not_found"}})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"null")
        except ValueError:
            body = None
        self._record(body)
        if self.path == "/v1/sessions":
            return self._send(200, {"session_id": "sess_" + uuid.uuid4().hex[:12], "status": "active"})
        if self.path.startswith("/v1/sessions/") and self.path.endswith("/end"):
            return self._send(200, {"session_id": self.path.split("/")[3], "status": "ended"})
        return self._send(403, {"error": {"code": "policy_denied"}, "decision": "deny",
                                "dispatch_attempted": False, "execution_performed": False})

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 9000), Handler).serve_forever()
