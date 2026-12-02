"""The channel-independent core.

Every channel (phone, browser voice, chat, and later email) goes through the
same four steps here:

1. ``Gateway.open_conversation`` asks Keel for a ``realtime.session`` permit.
   No active Keel session, no conversation: the channel must not answer.
2. ``Conversation.run_tool`` runs each tool the model asks for, only through
   Keel's managed MCP ``:call`` with this line's key. The model never holds a
   Keel key and never reaches a tool server itself.
3. A tool Keel holds for review is watched; once a person approves it, it is
   resumed exactly once while the conversation is still open, and the model is
   told the outcome.
4. ``Conversation.end`` ends the Keel session once, whatever ends the
   conversation (hang-up, time limit, error, restart).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx

from .config import Config, Line
from .keel import USER_AGENT, KeelClient, KeelError, KeelUnreachable, ToolOutcome

log = logging.getLogger("keel_channels")

CHANNEL_OF_KIND = {"phone_sip": "phone", "browser_voice": "voice", "chat": "chat"}


class Refused(Exception):
    """The conversation may not start. ``code`` is safe to log and show."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _ref(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:32]


@dataclass
class Hold:
    permit_id: str
    tool_name: str
    server: str
    tool: str
    arguments: dict[str, Any]
    idempotency_key: str
    claimed: bool = False
    finished: bool = False


@dataclass
class Conversation:
    id: str
    line: Line
    session_id: str
    keel: KeelClient
    started_at: float
    deadline: float
    gateway: "Gateway"
    tool_calls: int = 0
    outputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    holds: list[Hold] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    ended: bool = False
    end_state: str | None = None
    hangup: Callable[[str], None] | None = None  # set by the channel
    hangup_requested: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    # -- limits ----------------------------------------------------------
    def expired(self, now: float | None = None) -> bool:
        return (now if now is not None else self.gateway.clock()) >= self.deadline

    # -- tools -----------------------------------------------------------
    def _say(self, status: str, message_key: str, **extra: Any) -> dict[str, Any]:
        return {"status": status, "say": self.line.messages[message_key], **extra}

    def run_tool(self, call_id: str, name: str, arguments_json: str) -> dict[str, Any]:
        """Run one tool call the model asked for. Returns what the model is told."""
        with self.lock:
            if call_id in self.outputs:
                # A provider replay of the same call: never send it to Keel again.
                return self.outputs[call_id]
            if self.ended:
                return self._remember(call_id, self._say("not_done", "not_done", detail="conversation_ended"))
            spec = self.line.tool(name)
            if spec is None:
                # Refused here, before Keel is asked: the model only gets the tools in the config.
                return self._remember(call_id, self._say("not_allowed", "not_allowed", detail="tool_not_configured"))
            try:
                arguments = json.loads(arguments_json) if arguments_json else {}
            except ValueError:
                arguments = None
            if not isinstance(arguments, dict):
                return self._remember(call_id, self._say("not_done", "not_done", detail="arguments_invalid"))
            if self.tool_calls >= self.line.limits["max_tool_calls"]:
                return self._remember(call_id, self._say("not_done", "not_done", detail="tool_call_limit"))
            self.tool_calls += 1
            self.outputs[call_id] = {"status": "in_progress"}
        idempotency_key = "kc-tool-" + _ref(self.session_id, call_id)
        outcome = self.keel.mcp_call(
            server=spec.server,
            tool=spec.tool,
            arguments=arguments,
            idempotency_key=idempotency_key,
            session_id=self.session_id,
            metadata={
                "integration": "keel-channels",
                "line_id": self.line.line_id,
                "channel": CHANNEL_OF_KIND[self.line.kind],
                "tool_call_ref": _ref("call", self.session_id, call_id),
            },
            timeout=self.line.limits["tool_timeout_seconds"],
        )
        output = self._output_for(outcome, spec.name, arguments, idempotency_key, spec.server, spec.tool)
        with self.lock:
            return self._remember(call_id, output)

    def _remember(self, call_id: str, output: dict[str, Any]) -> dict[str, Any]:
        self.outputs[call_id] = output
        return output

    def _output_for(self, outcome: ToolOutcome, name: str, arguments: dict[str, Any],
                    idempotency_key: str, server: str, tool: str) -> dict[str, Any]:
        self.gateway.record("tool_" + outcome.kind, self.line.line_id)
        if outcome.kind == "done":
            return {"status": "done", "result": outcome.result}
        if outcome.kind == "tool_error":
            return {"status": "tool_error", "error": outcome.result}
        if outcome.kind == "review":
            with self.lock:
                self.holds.append(Hold(
                    permit_id=outcome.permit_id or "", tool_name=name, server=server, tool=tool,
                    arguments=arguments, idempotency_key=idempotency_key,
                ))
            return self._say("pending_review", "pending_review")
        if outcome.kind == "denied":
            return self._say("not_allowed", "not_allowed")
        if outcome.kind == "unauthorized":
            # The line's key was revoked or is wrong: fail closed and end the call.
            self.request_hangup("keel_key_refused")
            return self._say("not_done", "not_done")
        if outcome.kind == "not_done":
            return self._say("not_done", "not_done")
        return self._say("outcome_unknown", "outcome_unknown", do_not_retry=True)

    # -- held tools ------------------------------------------------------
    def poll_holds(self) -> None:
        """Check each held tool once; resume an approved one exactly once."""
        with self.lock:
            if self.ended:
                return
            pending = [h for h in self.holds if not h.finished and not h.claimed]
        for hold in pending:
            try:
                permit = self.keel.get_permit(hold.permit_id)
            except KeelError as exc:
                if exc.status == 401:
                    self.request_hangup("keel_key_refused")
                    return
                if exc.status < 500:
                    self._finish_hold(hold, self.line.messages["approved_not_done"])
                continue
            except KeelUnreachable:
                continue  # still held; try again next round
            decision, status = _permit_state(permit)
            if decision in ("deny", "denied", "reject", "rejected") or status in ("expired", "revoked", "denied"):
                self._finish_hold(hold, self.line.messages["approved_not_done"])
                continue
            if decision not in ("allow", "allowed") or status != "attested":
                continue
            with self.lock:
                if self.ended or hold.claimed or hold.finished:
                    continue
                hold.claimed = True
            # Same idempotency key as the held call: Keel runs the approved request
            # once and replays its answer if this is ever sent twice.
            outcome = self.keel.mcp_call(
                server=hold.server, tool=hold.tool, arguments=hold.arguments,
                idempotency_key=hold.idempotency_key, session_id=self.session_id,
                metadata={
                    "integration": "keel-channels",
                    "line_id": self.line.line_id,
                    "channel": CHANNEL_OF_KIND[self.line.kind],
                    "review_resume": True,
                },
                timeout=self.line.limits["tool_timeout_seconds"],
            )
            self.gateway.record("resume_" + outcome.kind, self.line.line_id)
            if outcome.kind == "review":
                with self.lock:
                    hold.claimed = False  # Keel is still settling the approval; ask again later
                continue
            if outcome.kind == "done":
                text = self.line.messages["approved_done"] + " Result: " + json.dumps(outcome.result)[:2000]
            elif outcome.kind == "unauthorized":
                self.request_hangup("keel_key_refused")
                text = self.line.messages["approved_not_done"]
            elif outcome.kind in ("denied", "not_done"):
                text = self.line.messages["approved_not_done"]
            elif outcome.kind == "tool_error":
                text = "The approved request was sent, and the tool answered with an error: " + str(outcome.result)[:500]
            else:
                text = self.line.messages["outcome_unknown"]
            self._finish_hold(hold, text, tool_name=hold.tool_name)

    def _finish_hold(self, hold: Hold, text: str, tool_name: str | None = None) -> None:
        with self.lock:
            hold.finished = True
            if not self.ended:
                self.notices.append(f"Update on the earlier request ({tool_name or hold.tool_name}): {text}")

    def pop_notices(self) -> list[str]:
        with self.lock:
            out, self.notices = self.notices, []
            return out

    # -- ending ----------------------------------------------------------
    def request_hangup(self, cause: str) -> None:
        with self.lock:
            if self.hangup_requested is None:
                self.hangup_requested = cause
            hangup = self.hangup
        if hangup is not None:
            try:
                hangup(cause)
            except Exception:  # the end below still runs
                log.warning("hangup_failed line=%s", self.line.line_id)

    def end(self, *, failed: bool, cause: str) -> str:
        """End the Keel session. Safe to call any number of times; only the first counts."""
        with self.lock:
            if self.ended:
                return self.end_state or "ended"
            self.ended = True
        try:
            self.keel.end_session(
                self.session_id, failed=failed,
                metadata={"ended_by": "keel-channels", "usage": "not_measured", "end_cause": cause},
            )
            state = "ended"
        except (KeelError, KeelUnreachable):
            # Keel expires the session on its own if this never arrives.
            state = "end_unconfirmed"
        with self.lock:
            self.end_state = state
        self.gateway._forget(self, state)
        return state


def _permit_state(permit: Any) -> tuple[str | None, str | None]:
    if not isinstance(permit, dict):
        return None, None
    inner = permit.get("permit") if isinstance(permit.get("permit"), dict) else permit
    decision = inner.get("decision")
    if isinstance(decision, dict):
        decision = decision.get("decision")
    status = inner.get("status") or inner.get("permit_status")
    return (
        decision.lower() if isinstance(decision, str) else None,
        status.lower() if isinstance(status, str) else None,
    )


@dataclass
class LineRuntime:
    line: Line
    keel: KeelClient | None
    state: str  # "setup_mode" | "ready" | "blocked"
    detail: str
    agent_name: str | None = None
    agent_principal_id: str | None = None
    active: dict[str, Conversation] = field(default_factory=dict)


class Gateway:
    """Holds the lines, their Keel clients and the open conversations."""

    def __init__(
        self,
        config: Config,
        env: Mapping[str, str] | None = None,
        *,
        state_dir: str | Path | None = None,
        keel_transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        hold_poll_seconds: float = 3.0,
        start_threads: bool = True,
    ):
        self.config = config
        self.env = dict(os.environ if env is None else env)
        self.clock = clock
        self.hold_poll_seconds = hold_poll_seconds
        self._keel_transport = keel_transport
        self._lock = threading.RLock()  # record() may run while it is held
        self._stop = threading.Event()
        self.counters: dict[str, int] = {}
        self.state_dir = Path(state_dir) if state_dir else None
        self.lines: dict[str, LineRuntime] = {}
        for line in config.lines:
            key = self.env.get(line.agent_key_secret, "").strip()
            keel = (
                KeelClient(base_url=config.keel_api_url, api_key=key, transport=keel_transport)
                if key else None
            )
            if line.blocked_reason:
                runtime = LineRuntime(line, keel, "blocked", line.blocked_reason)
            elif keel is None:
                runtime = LineRuntime(line, None, "setup_mode", "keel_key_missing")
            else:
                runtime = LineRuntime(line, keel, "setup_mode", "keel_key_not_checked")
            self.lines[line.line_id] = runtime
        self._reconcile_journal()
        self.check_lines()
        self._threads: list[threading.Thread] = []
        if start_threads:
            for target in (self._hold_loop, self._setup_loop):
                t = threading.Thread(target=target, daemon=True)
                t.start()
                self._threads.append(t)

    # -- setup mode ------------------------------------------------------
    def check_lines(self) -> None:
        """Leave setup mode only with a valid agent key for this config's project."""
        for runtime in self.lines.values():
            if runtime.state != "setup_mode" or runtime.keel is None:
                continue
            try:
                who = runtime.keel.whoami()
            except KeelError as exc:
                runtime.detail = "keel_key_refused" if exc.status in (401, 403) else "keel_check_failed"
                continue
            except KeelUnreachable:
                runtime.detail = "keel_unreachable"
                continue
            if who.get("verified") is not True or not who.get("agent_principal_id"):
                runtime.detail = "keel_key_not_an_agent_key"
                continue
            if str(who.get("project_id")) != self.config.project_id:
                runtime.detail = "keel_key_wrong_project"
                continue
            runtime.agent_name = str(who.get("agent_name") or "")
            runtime.agent_principal_id = str(who["agent_principal_id"])
            runtime.state, runtime.detail = "ready", "ok"
            log.info("line_ready line=%s", runtime.line.line_id)

    def _setup_loop(self) -> None:
        while not self._stop.wait(60):
            if any(r.state == "setup_mode" and r.keel for r in self.lines.values()):
                self.check_lines()

    @property
    def setup_mode(self) -> bool:
        return not any(r.state == "ready" for r in self.lines.values())

    # -- conversations ---------------------------------------------------
    def open_conversation(self, line_id: str, *, transport: str) -> Conversation:
        runtime = self.lines.get(line_id)
        if runtime is None:
            raise Refused("line_unknown")
        if runtime.state != "ready" or runtime.keel is None:
            self.record("refused_" + runtime.detail, line_id)
            raise Refused(runtime.detail if runtime.state == "blocked" else "setup_mode")
        line = runtime.line
        with self._lock:
            if len(runtime.active) >= line.limits["max_active_conversations"]:
                self.record("refused_capacity", line_id)
                raise Refused("line_at_capacity")
            cid = "conv_" + secrets.token_hex(12)
            runtime.active[cid] = None  # type: ignore[assignment]  # reserve the slot
        try:
            body = self._session_body(line, cid, transport)
            try:
                session = runtime.keel.open_session(body)
            except KeelError as exc:
                if exc.status == 401:
                    runtime.state, runtime.detail = "setup_mode", "keel_key_refused"
                raise Refused("keel_refused_session") from None
            except KeelUnreachable:
                raise Refused("keel_unreachable") from None
            session_id = session.get("session_id")
            if session.get("status") != "active" or not isinstance(session_id, str) or not session_id:
                raise Refused("keel_refused_session")
        except Refused as exc:
            with self._lock:
                runtime.active.pop(cid, None)
            self.record("refused_" + exc.code, line_id)
            raise
        now = self.clock()
        conv = Conversation(
            id=cid, line=line, session_id=session_id, keel=runtime.keel, started_at=now,
            deadline=now + line.limits["max_conversation_seconds"], gateway=self,
        )
        with self._lock:
            runtime.active[cid] = conv
        self._journal_add(conv)
        self.record("opened", line_id)
        return conv

    def _session_body(self, line: Line, cid: str, transport: str) -> dict[str, Any]:
        request_id = "kc-sess-" + uuid.uuid4().hex
        chat = line.kind == "chat"
        metadata: dict[str, Any] = {
            "integration": "keel-channels",
            "line_id": line.line_id,
            "channel": CHANNEL_OF_KIND[line.kind],
            "transport": transport,
            "provider_custody_mode": "customer_gateway",
            "provider_session_transport": (
                "server_live_sip" if line.kind == "phone_sip" else "server_unified_webrtc"
            ),
        }
        if line.provider == "openai_live_sip":
            metadata.update({
                "voice_api": "live",
                "delegation_type": "responses",
                "delegation_provider": "openai",
                "delegation_model": line.backend_model,
            })
        return {
            "permit": {
                "project_id": self.config.project_id,
                "idempotency_key": request_id,
                "subject": {
                    "type": "user",
                    # An opaque per-conversation reference. Never a phone number.
                    "id": "party:" + _ref("party", cid),
                    "attributes": {"channel": CHANNEL_OF_KIND[line.kind]},
                },
                "action": {"name": "realtime.session", "attributes": {"surface": line.line_id}},
                "resource": {
                    "type": "realtime_session",
                    "id": request_id,
                    "attributes": {
                        "provider": "openai",
                        "model": line.model,
                        "modality": "text" if chat else "voice",
                        "estimated_input_tokens": 0,
                        "estimated_output_tokens": 0,
                        "max_output_tokens_requested": 800,
                    },
                },
                "context": {
                    "user_agent": USER_AGENT,
                    "provider_meta": {"provider": "openai", "model": line.model},
                },
            },
            "metadata": metadata,
            "risk_budget_total_micros": line.session_budget_micros,
        }

    def _forget(self, conv: Conversation, state: str) -> None:
        runtime = self.lines.get(conv.line.line_id)
        with self._lock:
            if runtime is not None:
                runtime.active.pop(conv.id, None)
        self._journal_remove(conv.session_id)
        self.record("end_" + state, conv.line.line_id)

    def conversations(self) -> list[Conversation]:
        with self._lock:
            return [c for r in self.lines.values() for c in r.active.values() if c is not None]

    def active_count(self) -> int:
        return len(self.conversations())

    # -- held tools ------------------------------------------------------
    def poll_holds_once(self) -> None:
        for conv in self.conversations():
            try:
                conv.poll_holds()
            except Exception:
                log.exception("hold_poll_failed line=%s", conv.line.line_id)

    def _hold_loop(self) -> None:
        while not self._stop.wait(self.hold_poll_seconds):
            self.poll_holds_once()

    # -- restart reconciliation -----------------------------------------
    # The journal holds only Keel session ids and line ids, so a restart can end
    # sessions a crash left open. It never re-answers or re-dials anything.
    def _journal_path(self) -> Path | None:
        return self.state_dir / "open-sessions.json" if self.state_dir else None

    def _journal_read(self) -> dict[str, str]:
        path = self._journal_path()
        if not path or not path.exists():
            return {}
        try:
            data = json.loads(path.read_text())
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _journal_write(self, data: dict[str, str]) -> None:
        path = self._journal_path()
        if not path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path)

    def _journal_add(self, conv: Conversation) -> None:
        with self._lock:
            data = self._journal_read()
            data[conv.session_id] = conv.line.line_id
            self._journal_write(data)

    def _journal_remove(self, session_id: str) -> None:
        with self._lock:
            data = self._journal_read()
            if data.pop(session_id, None) is not None:
                self._journal_write(data)

    def _reconcile_journal(self) -> None:
        left = self._journal_read()
        if not left:
            return
        keep: dict[str, str] = {}
        for session_id, line_id in left.items():
            runtime = self.lines.get(line_id)
            if runtime is None or runtime.keel is None:
                keep[session_id] = line_id
                continue
            try:
                runtime.keel.end_session(
                    session_id, failed=True,
                    metadata={"ended_by": "keel-channels", "usage": "not_measured", "end_cause": "gateway_restarted"},
                )
                self.record("restart_ended_session", line_id)
            except KeelError:
                self.record("restart_end_refused", line_id)  # already ended or expired
            except KeelUnreachable:
                keep[session_id] = line_id
        self._journal_write(keep)

    # -- status ----------------------------------------------------------
    def record(self, event: str, line_id: str) -> None:
        with self._lock:
            key = f"{line_id}:{event}"
            self.counters[key] = self.counters.get(key, 0) + 1
        log.info("%s line=%s", event, line_id)

    def health(self) -> dict[str, Any]:
        from . import __version__

        lines = []
        for r in self.lines.values():
            lines.append({
                **r.line.public_view(),
                "state": r.state,
                "detail": r.detail,
                "agent_name": r.agent_name,
                "active_conversations": sum(1 for c in r.active.values() if c is not None),
            })
        return {
            "service": "keel-channels",
            "version": __version__,
            "status": "setup_mode" if self.setup_mode else "ready",
            "project_id": self.config.project_id,
            "config_digest": self.config.digest,
            "lines": lines,
            "notice": "Experimental, customer-operated software. Not qualified for any regulated use.",
        }

    def shutdown(self) -> None:
        self._stop.set()
        for conv in self.conversations():
            conv.request_hangup("gateway_stopping")
            conv.end(failed=True, cause="gateway_stopping")
