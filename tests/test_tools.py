"""Tools run only through Keel permits; hold, resume exactly once; fail closed."""

import httpx

from fakes import deny_answer, incoming_call, live_started, live_tool_call, ok_result, phone_line, review_answer


def start_call(h):
    raw, headers = incoming_call()
    assert h.client.post("/webhooks/openai/live", content=raw, headers=headers).json()["state"] == "answered"
    conv, sock, _ = list(h.phone.workers.values())[-1]
    sock.push(live_started())
    return conv, sock


def test_allowed_tool_runs_through_keel_call_with_the_session(harness):
    h = harness()
    h.keel.tool_answers["list_issues"] = [(200, ok_result({"issues": [1, 2]}))]
    conv, sock = start_call(h)
    sock.push(live_tool_call("list_issues", {"repo": "x"}))
    sock.hang_up()
    h.run(h.phone)
    [req] = h.keel.mcp_requests()
    assert req["path"] == "/v1/mcp/servers/github/tools/list_issues:call"
    assert req["headers"]["x-keel-session-id"] == conv.session_id
    assert req["headers"]["authorization"].startswith("Bearer keel_sk_")
    assert req["json"]["requested_action"] == "mcp.tool.call"
    assert req["json"]["arguments"] == {"repo": "x"}
    assert sock.outputs() == [{"status": "done", "result": {"issues": [1, 2]}}]


def test_tool_not_in_config_is_refused_before_keel(harness):
    h = harness()
    conv, sock = start_call(h)
    sock.push(live_tool_call("delete_repo", {}))
    sock.hang_up()
    h.run(h.phone)
    assert not h.keel.mcp_requests()
    assert sock.outputs()[0]["status"] == "not_allowed"


def test_denied_tool_never_reaches_the_tool_server(harness):
    h = harness()
    h.keel.tool_answers["create_issue"] = [(403, deny_answer())]
    conv, sock = start_call(h)
    sock.push(live_tool_call("create_issue", {"title": "t"}))
    sock.hang_up()
    h.run(h.phone)
    assert h.keel.dispatched == []
    out = sock.outputs()[0]
    assert out["status"] == "not_allowed" and "nothing was done" in out["say"]


def test_held_tool_says_pending_then_resumes_exactly_once_after_approval(harness):
    h = harness()
    h.keel.tool_answers["create_issue"] = [(403, review_answer("permit-1")), (200, ok_result({"number": 7}))]
    h.keel.permits["permit-1"] = {"decision": "review", "status": "pending"}
    conv, sock = start_call(h)
    sock.push(live_tool_call("create_issue", {"title": "t"}))
    conv, sock, thread = h.run(h.phone, background=True)
    h.wait(lambda: sock.outputs())
    assert sock.outputs()[0]["status"] == "pending_review"
    assert h.keel.dispatched == []

    h.gateway.poll_holds_once()  # still pending: nothing runs
    assert h.keel.dispatched == []

    h.keel.permits["permit-1"] = {"decision": "allow", "status": "attested"}
    h.gateway.poll_holds_once()
    h.gateway.poll_holds_once()  # a second look must not run it again
    assert len(h.keel.dispatched) == 1
    first_key = h.keel.mcp_requests()[0]["json"]["idempotency_key"]
    assert h.keel.dispatched[0][1] == first_key  # resumed with the held request's own key
    h.wait(lambda: any("approved and is now done" in t for t in sock.instructions()))
    sock.hang_up()
    thread.join(2)
    assert len(h.keel.ended) == 1


def test_rejected_hold_tells_the_person_nothing_was_done(harness):
    h = harness()
    h.keel.tool_answers["create_issue"] = [(403, review_answer("permit-2"))]
    h.keel.permits["permit-2"] = {"decision": "deny", "status": "denied"}
    conv, sock = start_call(h)
    sock.push(live_tool_call("create_issue", {"title": "t"}))
    conv, sock, thread = h.run(h.phone, background=True)
    h.wait(lambda: sock.outputs())
    h.gateway.poll_holds_once()
    h.wait(lambda: any("not approved" in t for t in sock.instructions()))
    assert h.keel.dispatched == []
    sock.hang_up()
    thread.join(2)


def test_hold_is_abandoned_when_the_conversation_ends(harness):
    h = harness()
    h.keel.tool_answers["create_issue"] = [(403, review_answer("permit-3"))]
    conv, sock = start_call(h)
    sock.push(live_tool_call("create_issue", {"title": "t"}))
    sock.hang_up()
    h.run(h.phone)
    h.keel.permits["permit-3"] = {"decision": "allow", "status": "attested"}
    conv.poll_holds()
    assert h.keel.dispatched == []
    assert len(h.keel.mcp_requests()) == 1


def test_keel_unreachable_before_sending_means_not_done(harness):
    h = harness()
    conv, sock = start_call(h)
    h.keel.unreachable = True
    sock.push(live_tool_call("list_issues", {"repo": "x"}))
    sock.hang_up()
    h.run(h.phone)
    assert sock.outputs()[0]["status"] == "not_done"


def test_timeout_after_sending_means_outcome_unknown_never_retried(harness):
    h = harness()
    conv, sock = start_call(h)
    h.keel.timeout_paths.add("/v1/mcp/servers/github/tools/create_issue:call")
    sock.push(live_tool_call("create_issue", {"title": "t"}, call_id="c1"))
    sock.push(live_tool_call("create_issue", {"title": "t"}, call_id="c1"))  # provider replay
    sock.hang_up()
    h.run(h.phone)
    outs = sock.outputs()
    assert outs[0]["status"] == "outcome_unknown" and outs[0]["do_not_retry"] is True
    assert len(h.keel.mcp_requests()) == 1  # the replayed call id was not resent


def test_tool_call_limit(harness):
    h = harness(lines=[phone_line(limits={"max_tool_calls": 1})])
    conv, sock = start_call(h)
    sock.push(live_tool_call("list_issues", {"repo": "x"}, call_id="a"))
    sock.push(live_tool_call("list_issues", {"repo": "x"}, call_id="b"))
    sock.hang_up()
    h.run(h.phone)
    assert [o["status"] for o in sock.outputs()] == ["done", "not_done"]
    assert len(h.keel.mcp_requests()) == 1


def test_revoked_key_mid_call_fails_closed_and_ends_once(harness):
    h = harness()
    h.keel.tool_answers["list_issues"] = [(401, {"error": {"code": "invalid_api_key"}})]
    h.keel.end_status = 401
    conv, sock = start_call(h)
    sock.push(live_tool_call("list_issues", {"repo": "x"}))
    sock.push(live_tool_call("list_issues", {"repo": "y"}, call_id="call_2"))
    _, _, cause = h.run(h.phone)
    assert cause == "keel_key_refused"
    assert sock.outputs()[0]["status"] == "not_done"
    assert "openai.hangup" in h.log.kinds()
    assert len(h.keel.mcp_requests()) == 1
    assert len(h.keel.ended) == 1 and conv.end_state == "end_unconfirmed"


def test_bad_arguments_are_not_sent(harness):
    h = harness()
    conv, sock = start_call(h)
    sock.push(live_tool_call("list_issues", "not json"))
    sock.hang_up()
    h.run(h.phone)
    assert not h.keel.mcp_requests()
    assert sock.outputs()[0]["status"] == "not_done"


def test_classify_call_edge_cases():
    from keel_channels.keel import classify_call

    assert classify_call(200, {"unexpected": True}).kind == "unknown"
    assert classify_call(500, {"dispatch_attempted": False, "execution_performed": False}).kind == "not_done"
    assert classify_call(502, {"error": "upstream"}).kind == "unknown"
    assert classify_call(429, {"dispatch_attempted": False, "execution_performed": False}).kind == "not_done"
    assert classify_call(200, {"jsonrpc": "2.0", "error": {"message": "bad"}}).kind == "tool_error"
    # A review without the no-dispatch flags is not trusted as a hold.
    body = review_answer("p")
    body["dispatch_attempted"] = None
    assert classify_call(403, body).kind != "review"
