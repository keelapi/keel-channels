import time

from fakes import WEBHOOK_SECRET
from keel_channels import webhooks


def _headers(raw, ts, secret=WEBHOOK_SECRET):
    return {
        "webhook-id": "wh_1",
        "webhook-timestamp": str(ts),
        "webhook-signature": webhooks.sign(raw, secret=secret, webhook_id="wh_1", timestamp=ts),
    }


def test_valid_signature():
    raw, ts = b'{"a":1}', int(time.time())
    assert webhooks.verify(raw, _headers(raw, ts), secret=WEBHOOK_SECRET)


def test_one_of_several_signatures_may_match():
    raw, ts = b'{"a":1}', int(time.time())
    headers = _headers(raw, ts)
    headers["webhook-signature"] = "v1,AAAA " + headers["webhook-signature"]
    assert webhooks.verify(raw, headers, secret=WEBHOOK_SECRET)


def test_tampered_body_wrong_secret_missing_or_stale():
    raw, ts = b'{"a":1}', int(time.time())
    headers = _headers(raw, ts)
    assert not webhooks.verify(b'{"a":2}', headers, secret=WEBHOOK_SECRET)
    other = "whsec_" + "b3RoZXItb3RoZXItb3RoZXItb3RoZXIhIQ=="
    assert not webhooks.verify(raw, headers, secret=other)
    assert not webhooks.verify(raw, {k: v for k, v in headers.items() if k != "webhook-signature"}, secret=WEBHOOK_SECRET)
    old = ts - 3600
    assert not webhooks.verify(raw, _headers(raw, old), secret=WEBHOOK_SECRET)
    assert not webhooks.verify(raw, headers, secret="not-a-secret")
