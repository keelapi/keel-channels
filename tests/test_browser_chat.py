"""Browser voice and typed chat: Keel first, page token, gateway-run tools, end once."""

import json

from fakes import KEEL_KEY, PAGE_TOKEN, ok_result, realtime_tool_call, web_line

OFFER = "v=0\r\no=- offer\r\n"


def start(h, path="/browser-voice/web-voice/session", token=PAGE_TOKEN):
    headers = {"content-type": "application/sdp"}
    if token:
        headers["authorization"] = "Bearer " + token
    return h.client.post(path, content=OFFER, headers=headers)


def test_page_token_required(harness):
    h = harness()
    assert start(h, token=None).status_code == 401
    assert start(h, token="wrong-token-wrong-token").status_code == 401
    assert "keel.open_session" not in h.log.kinds() and not h.openai.requests


def test_public_line_needs_no_token(harness):
    h = harness(lines=[web_line(access="public")])
    assert start(h, token=None).status_code == 201


def test_keel_session_before_provider_session_and_answer_returned(harness):
    h = harness()
    r = start(h)
    assert r.status_code == 201
    assert r.headers["content-type"].startswith("application/sdp")
    assert r.text.startswith("v=0")
    kinds = h.log.kinds()
    assert kinds.index("keel.open_session") < kinds.index("openai.create_call") < kinds.index("openai.attach")
    created = next(d for k, d in h.log.entries if k == "openai.create_call")
    assert KEEL_KEY not in created and '"type":"realtime"' in created and '"audio"' in created


def test_refused_permit_creates_no_provider_session(harness):
    h = harness()
    h.keel.session_status = 403
    r = start(h)
    assert r.status_code == 403 and r.json()["code"] == "keel_refused_session"
    assert "openai.create_call" not in h.log.kinds()


def test_provider_failure_ends_keel_session_failed(harness):
    h = harness()
    h.openai.create_status = 500
    assert start(h).status_code == 502
    assert len(h.keel.ended) == 1 and h.keel.ended[0][1]["failed"] is True


def test_tools_run_on_the_gateway_sideband(harness):
    h = harness()
    h.keel.tool_answers["list_issues"] = [(200, ok_result({"n": 3}))]
    start(h)
    conv, sock, _ = list(h.browser.workers.values())[-1]
    sock.push(realtime_tool_call("list_issues", {"repo": "x"}))
    sock.hang_up()
    h.run(h.browser)
    assert sock.outputs() == [{"status": "done", "result": {"n": 3}}]
    assert sock.sent[0]["type"] == "conversation.item.create"
    assert len(h.keel.ended) == 1


def test_end_endpoint_needs_the_end_token_and_ends_once(harness):
    h = harness()
    r = start(h)
    cid, token = r.headers["x-conversation-id"], r.headers["x-conversation-end-token"]
    bad = h.client.post("/browser-voice/web-voice/end", json={"conversation_id": cid, "end_token": "nope"})
    assert bad.status_code == 403
    ok = h.client.post("/browser-voice/web-voice/end", json={"conversation_id": cid, "end_token": token})
    assert ok.status_code == 200 and ok.json()["keel_session"] == "ended"
    assert "openai.hangup" in h.log.kinds()
    # the sideband loop notices and does not end it a second time
    h.run(h.browser)
    assert len(h.keel.ended) == 1


def test_chat_is_text_only_with_its_own_session(harness):
    h = harness()
    r = start(h, path="/chat/web-chat/session")
    assert r.status_code == 201
    created = next(d for k, d in h.log.entries if k == "openai.create_call")
    assert '"output_modalities":["text"]' in created and '"audio"' not in created
    opened = [d for k, d in h.log.entries if k == "keel.open_session"][0]
    assert opened["permit"]["resource"]["attributes"]["modality"] == "text"
    assert opened["permit"]["subject"]["attributes"]["channel"] == "chat"


def test_lines_and_page(harness):
    h = harness()
    lines = h.client.get("/lines").json()["lines"]
    assert {l["line_id"] for l in lines} == {"web-voice", "web-chat"}
    page = h.client.get("/")
    assert page.status_code == 200 and "Talk to the agent" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert KEEL_KEY not in page.text and json.dumps(lines).find("agent_key_secret") == -1
