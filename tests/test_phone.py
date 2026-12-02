"""Phone (SIP) channel: signature, Keel-before-answer, refusals, hang-up and limits."""

import json

from fakes import (
    CALLER, KEEL_KEY, OPENAI_KEY, WEBHOOK_SECRET, env, incoming_call, live_started,
    live_tool_call, phone_line,
)


def post_call(h, **kw):
    raw, headers = incoming_call(**kw)
    return h.client.post("/webhooks/openai/live", content=raw, headers=headers)


def test_unsigned_or_badly_signed_webhook_is_401_and_opens_nothing(harness):
    h = harness()
    assert post_call(h, signed=False).status_code == 401
    other = "whsec_" + "b3RoZXItb3RoZXItb3RoZXItb3RoZXIhIQ=="
    assert post_call(h, secret=other).status_code == 401
    assert "keel.open_session" not in h.log.kinds()
    assert not h.openai.requests


def test_keel_session_opens_before_the_call_is_answered(harness):
    h = harness()
    r = post_call(h)
    assert r.status_code == 200 and r.json()["state"] == "answered"
    kinds = h.log.kinds()
    assert kinds.index("keel.open_session") < kinds.index("openai.accept") < kinds.index("openai.attach")
    opened = h.keel.requests[[r["path"] for r in h.keel.requests].index("/v1/sessions")]["json"]
    assert opened["permit"]["action"] == {"name": "realtime.session", "attributes": {"surface": "support-phone"}}
    assert opened["risk_budget_total_micros"] == 2500000
    assert opened["metadata"]["delegation_model"] == "gpt-backend"


def test_keel_refusal_means_hang_up_never_answer(harness):
    h = harness()
    h.keel.session_status = 403
    r = post_call(h)
    assert r.json()["state"] == "refused_keel_refused_session"
    assert "openai.accept" not in h.log.kinds()
    assert "openai.hangup" in h.log.kinds()


def test_keel_unreachable_means_hang_up_never_answer(harness):
    h = harness()
    h.keel.unreachable = True
    r = post_call(h)
    assert r.json()["state"] == "refused_keel_unreachable"
    assert "openai.accept" not in h.log.kinds()
    assert "openai.hangup" in h.log.kinds()


def test_webhook_redelivery_does_not_open_a_second_session(harness):
    h = harness()
    raw, headers = incoming_call()
    assert h.client.post("/webhooks/openai/live", content=raw, headers=headers).json()["state"] == "answered"
    again = h.client.post("/webhooks/openai/live", content=raw, headers=headers)
    assert again.json()["state"] == "answered"
    assert h.keel.sessions_opened == 1
    assert h.log.kinds().count("openai.accept") == 1


def test_unknown_destination_is_not_answered(harness):
    h = harness()
    r = post_call(h, to="sip:+15550199@sip.example.net")
    assert r.json()["state"] == "refused_destination_unknown"
    assert "keel.open_session" not in h.log.kinds() and "openai.accept" not in h.log.kinds()


def test_allowed_callers_is_a_routing_filter(harness):
    h = harness(routes={"support-phone": {"to_uris": ["sip:+15550100@sip.example.net"], "allowed_callers": ["+15550999"]}})
    assert post_call(h).json()["state"] == "refused_caller_not_allowed"
    assert "keel.open_session" not in h.log.kinds()
    assert post_call(h, session_id="live_call2", caller="+15550999").json()["state"] == "answered"


def test_no_opening_line_means_the_line_does_not_answer(harness):
    h = harness(lines=[phone_line(opening_line=None)])
    r = post_call(h)
    assert r.json()["state"] == "refused_opening_line_required"
    assert "keel.open_session" not in h.log.kinds() and "openai.accept" not in h.log.kinds()
    assert h.client.get("/health").json()["lines"][0]["detail"] == "opening_line_required"


def test_opening_line_is_spoken_first_after_the_provider_confirms_its_config(harness):
    h = harness()
    post_call(h)
    conv, sock, _ = h.run(h.phone, background=True)
    sock.push(live_started())
    h.wait(lambda: sock.instructions())
    assert "Hello, this is an AI assistant." in sock.instructions()[0]


def test_opening_line_none_sends_nothing_first(harness):
    h = harness(lines=[phone_line(opening_line="none")])
    post_call(h)
    conv, sock, _ = h.run(h.phone, background=True)
    sock.push(live_started())
    sock.push(live_tool_call("list_issues", {"repo": "x"}))
    h.wait(lambda: sock.outputs())
    assert sock.instructions() == []


def test_hangup_ends_the_keel_session_once(harness):
    h = harness()
    post_call(h)
    sock_events = [live_started(), {"type": "session.closed", "session": {"id": "live_call1"}}]
    conv, sock, cause = None, None, None
    conv, sock, _ = list(h.phone.workers.values())[-1][0], list(h.phone.workers.values())[-1][1], None
    for e in sock_events:
        sock.push(e)
    _, _, cause = h.run(h.phone)
    assert cause == "provider_closed"
    assert len(h.keel.ended) == 1
    assert h.keel.ended[0][1]["failed"] is False
    assert conv.end(failed=True, cause="again") == "ended"  # idempotent
    assert len(h.keel.ended) == 1
    assert h.gateway.active_count() == 0


def test_socket_drop_ends_session_once(harness):
    h = harness()
    post_call(h)
    conv, sock, _ = list(h.phone.workers.values())[-1][0], list(h.phone.workers.values())[-1][1], None
    sock.hang_up()
    h.run(h.phone)
    assert len(h.keel.ended) == 1


def test_accept_failure_ends_the_keel_session_failed(harness):
    h = harness()
    h.openai.accept_status = 500
    assert post_call(h).json()["state"] == "accept_failed"
    assert len(h.keel.ended) == 1 and h.keel.ended[0][1]["failed"] is True


def test_time_limit_hangs_up_and_ends(harness):
    h = harness(lines=[phone_line(limits={"max_conversation_seconds": 30})])
    post_call(h)
    conv = list(h.phone.workers.values())[-1][0]
    conv.deadline = 0  # the limit has passed
    _, _, cause = h.run(h.phone)
    assert cause == "time_limit"
    assert "openai.hangup" in h.log.kinds()
    assert len(h.keel.ended) == 1


def test_capacity_limit(harness):
    h = harness(lines=[phone_line(limits={"max_active_conversations": 1})])
    assert post_call(h).json()["state"] == "answered"
    assert post_call(h, session_id="live_call2").json()["state"] == "refused_line_at_capacity"
    assert h.keel.sessions_opened == 1


def test_provider_running_a_different_config_is_hung_up(harness):
    h = harness()
    post_call(h)
    sock = list(h.phone.workers.values())[-1][1]
    sock.push(live_started(tools=("list_issues", "create_issue", "shell")))
    _, _, cause = h.run(h.phone)
    assert cause == "sideband_provider_config_not_acknowledged"
    assert "openai.hangup" in h.log.kinds()
    assert h.keel.ended[0][1]["failed"] is True


def test_tool_call_before_config_ack_is_refused(harness):
    h = harness()
    post_call(h)
    sock = list(h.phone.workers.values())[-1][1]
    sock.push(live_tool_call("list_issues", {"repo": "x"}))
    h.run(h.phone)
    assert not h.keel.mcp_requests()


def test_provider_side_tool_ends_the_call(harness):
    h = harness()
    post_call(h)
    sock = list(h.phone.workers.values())[-1][1]
    sock.push(live_started())
    sock.push({"type": "response.event", "event": {"type": "response.output_item.done",
                                                   "item": {"type": "web_search_call"}}})
    _, _, cause = h.run(h.phone)
    assert cause == "sideband_provider_unexpected_tool"
    assert not h.keel.mcp_requests()


def test_nothing_secret_or_spoken_reaches_keel(harness):
    h = harness()
    post_call(h)
    sock = list(h.phone.workers.values())[-1][1]
    sock.push(live_started())
    sock.push(live_tool_call("list_issues", {"repo": "x"}))
    sock.push({"type": "session.closed", "session": {"id": "live_call1"}})
    h.run(h.phone)
    everything = json.dumps([r["json"] for r in h.keel.requests]) + json.dumps([r["headers"] for r in h.keel.requests])
    for needle in (OPENAI_KEY, WEBHOOK_SECRET, CALLER, "Hello, this is an AI assistant", "live_call1"):
        assert needle not in everything


def test_the_model_never_holds_a_keel_key(harness):
    h = harness()
    post_call(h)
    sent_to_openai = json.dumps(h.openai.requests)
    assert KEEL_KEY not in sent_to_openai
    accept = next(d for k, d in h.log.entries if k == "openai.accept")
    assert KEEL_KEY not in json.dumps(accept)
    assert "KEEL_LINE_PHONE_KEY" not in json.dumps(accept)  # not even the secret's name


def test_phone_not_configured_without_webhook_secret(harness):
    h = harness(environ=env(OPENAI_WEBHOOK_SECRET=""))
    assert post_call(h).status_code == 503
    assert "keel.open_session" not in h.log.kinds()
