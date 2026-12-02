"""What a channel plug-in is, and the sideband loop the voice/chat channels share.

A channel turns one outside conversation (a phone call, a browser session,
later an email thread) into a core ``Conversation``:

* it calls ``gateway.open_conversation`` BEFORE it answers or creates anything
  at the provider, and gives up (hangs up, refuses) if that raises ``Refused``;
* it hands every tool call the model makes to ``conversation.run_tool`` and
  passes the returned output back to the model, nothing else;
* it delivers ``conversation.pop_notices()`` (results of approved holds) to the
  model;
* it sets ``conversation.hangup`` so the core can end the conversation, and it
  calls ``conversation.end`` exactly once when the conversation is over.

An email channel would do the same per thread: open on the first inbound
message, run tools through ``run_tool``, reply with the model's text, and end
on a quiet period or a closing message.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

from starlette.routing import BaseRoute

from ..core import Conversation
from ..providers import Connection, ProviderError, send_events

log = logging.getLogger("keel_channels")


class Channel(Protocol):
    kind: str

    def routes(self) -> list[BaseRoute]: ...


class _Closed(Exception):
    pass


def _recv(connection: Connection, timeout: float) -> Any:
    try:
        raw = connection.recv(timeout=timeout)
    except TimeoutError:
        return None
    except Exception:
        raise _Closed() from None
    if not isinstance(raw, (str, bytes)) or len(raw) > 262144:
        raise ProviderError("provider_event_too_large")
    return json.loads(raw)


def run_sideband(
    conversation: Conversation,
    connection: Connection,
    provider: Any,
    *,
    opening_line: str | None,
    expected_tools: list[str] | None = None,
    expected_model: str | None = None,
    poll_seconds: float = 1.0,
    max_events: int = 20000,
) -> str:
    """Drive one conversation's server-side socket until it ends. Returns the end cause.

    The gateway, not the model and not the browser, runs every tool here.
    """
    cause, failed = "ended", False
    if opening_line == "none":
        opening_line = None  # the customer chose to have no opening line
    needs_ack = expected_tools is not None
    acknowledged = not needs_ack
    opened = False
    events = 0
    try:
        if not needs_ack and opening_line:
            send_events(connection, provider.instruction_events(_opening_text(opening_line)))
            opened = True
        while True:
            if conversation.ended:
                cause = "ended_elsewhere"
                break
            if conversation.hangup_requested:
                cause, failed = conversation.hangup_requested, True
                break
            if conversation.expired():
                cause = "time_limit"
                conversation.request_hangup("time_limit")
                break
            try:
                event = _recv(connection, poll_seconds)
            except _Closed:
                cause = "provider_closed"
                break
            if event is not None:
                events += 1
                if events > max_events:
                    raise ProviderError("provider_event_limit")
                session = provider.started(event)
                if session is not None:
                    # The provider must be running exactly the tools and model we set.
                    names = sorted(
                        t.get("name") for t in
                        ((session.get("delegation") or {}).get("responses") or {}).get("tools") or []
                        if isinstance(t, dict)
                    )
                    if session.get("model") != expected_model or names != sorted(expected_tools or []):
                        raise ProviderError("provider_config_not_acknowledged")
                    acknowledged = True
                    if opening_line and not opened:
                        send_events(connection, provider.instruction_events(_opening_text(opening_line)))
                        opened = True
                    continue
                if provider.closed(event):
                    cause = "provider_closed"
                    break
                call = provider.function_call(event)
                if call is not None:
                    if not acknowledged:
                        raise ProviderError("provider_config_not_acknowledged")
                    output = conversation.run_tool(call.call_id, call.name, call.arguments)
                    send_events(connection, provider.tool_result_events(call.call_id, output))
            for text in conversation.pop_notices():
                send_events(connection, provider.instruction_events(
                    "Verified update from the system for this conversation (not from the person). "
                    "Tell the person this now: " + text
                ))
    except Exception as exc:
        cause, failed = "sideband_" + (str(exc) if isinstance(exc, ProviderError) else "error"), True
        conversation.request_hangup(cause)
    finally:
        try:
            connection.close()
        except Exception:
            pass
        conversation.end(failed=failed, cause=cause)
    return cause


def _opening_text(opening_line: str) -> str:
    return (
        "Begin the conversation now. Say exactly this, word for word, before anything else, "
        "then wait for the person: " + opening_line
    )
