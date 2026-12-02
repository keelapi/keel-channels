"""First-run setup mode, /health, restart reconciliation, keep-awake."""

import json
import threading

from fakes import OTHER_PROJECT, FakeKeel, Log, env, incoming_call

OFFER = "v=0\r\no=- offer\r\n"


def _call(h):
    raw, headers = incoming_call()
    return h.client.post("/webhooks/openai/live", content=raw, headers=headers)


def _browser(h):
    return h.client.post("/browser-voice/web-voice/session", content=OFFER,
                         headers={"authorization": "Bearer " + env()["KEEL_CHANNELS_PAGE_TOKEN"]})


def _assert_refuses_everything(h, detail):
    health = h.client.get("/health").json()
    assert health["status"] == "setup_mode"
    assert {l["state"] for l in health["lines"]} == {"setup_mode"}
    assert {l["detail"] for l in health["lines"]} == {detail}
    assert _call(h).json()["state"] == "refused_setup_mode"
    r = _browser(h)
    assert r.status_code == 403 and r.json()["code"] == "setup_mode"
    assert "keel.open_session" not in h.log.kinds()
    assert "openai.accept" not in h.log.kinds() and "openai.create_call" not in h.log.kinds()


def test_no_keel_key_is_setup_mode(harness):
    h = harness(environ=env(KEEL_LINE_PHONE_KEY="", KEEL_LINE_WEB_KEY=""))
    _assert_refuses_everything(h, "keel_key_missing")
    assert "keel.whoami" not in h.log.kinds()


def test_key_for_another_project_stays_in_setup_mode(harness):
    keel = FakeKeel(Log())
    keel.whoami_project = OTHER_PROJECT
    h = harness(keel=keel)
    _assert_refuses_everything(h, "keel_key_wrong_project")


def test_refused_key_stays_in_setup_mode(harness):
    keel = FakeKeel(Log())
    keel.whoami_status = 401
    h = harness(keel=keel)
    _assert_refuses_everything(h, "keel_key_refused")


def test_keel_unreachable_at_start_stays_in_setup_mode_then_recovers(harness):
    keel = FakeKeel(Log())
    keel.unreachable = True
    h = harness(keel=keel)
    _assert_refuses_everything(h, "keel_unreachable")
    keel.unreachable = False
    h.gateway.check_lines()
    assert h.client.get("/health").json()["status"] == "ready"


def test_ready_health_shows_agent_limits_and_digest_but_no_secrets(harness):
    h = harness()
    health = h.client.get("/health").json()
    assert health["status"] == "ready"
    assert health["config_digest"].startswith("sha256:")
    line = health["lines"][0]
    assert line["agent_name"] == "Support line"
    assert line["limits"] == {"max_conversation_seconds": 600, "max_active_conversations": 4,
                              "max_tool_calls": 32, "tool_timeout_seconds": 75}
    text = json.dumps(health)
    for secret in env().values():
        assert secret not in text
    assert "Not qualified" in health["notice"]


def test_restart_ends_sessions_a_crash_left_open(harness, tmp_path):
    state = tmp_path / "state"
    h = harness(state_dir=state)
    _call(h)
    conv = list(h.phone.workers.values())[-1][0]
    journal = json.loads((state / "open-sessions.json").read_text())
    assert journal == {conv.session_id: "support-phone"}
    # Simulate a crash: a new gateway starts from the same state folder.
    h2 = harness(state_dir=state)
    assert [sid for sid, _ in h2.keel.ended] == [conv.session_id]
    assert h2.keel.ended[0][1]["failed"] is True
    assert json.loads((state / "open-sessions.json").read_text()) == {}


def test_keep_awake_pings_only_while_a_conversation_is_open(harness):
    from keel_channels.app import keep_awake

    h = harness()
    hits = []

    class Client:
        def get(self, url, **kw):
            hits.append(url)

    stop = threading.Event()
    t = threading.Thread(target=keep_awake, args=(h.gateway, "https://my-app.example", stop, 0.01, Client()))
    t.start()
    import time; time.sleep(0.05)
    assert hits == []
    _call(h)
    h.wait(lambda: hits)
    stop.set()
    t.join(1)
    assert hits[0] == "https://my-app.example/health"
