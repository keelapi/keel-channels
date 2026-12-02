"""Check OpenAI webhook signatures (the Standard Webhooks scheme OpenAI uses).

Signed content is ``{webhook-id}.{webhook-timestamp}.{raw body}``, HMAC-SHA256
with the base64 key after ``whsec_``. The ``webhook-signature`` header holds
one or more space-separated ``v1,<base64>`` values. A request older or newer
than the tolerance is refused, so a captured request cannot be replayed later.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time
from typing import Mapping


def secret_is_valid(secret: str) -> bool:
    if not isinstance(secret, str) or not secret.startswith("whsec_"):
        return False
    try:
        return len(base64.b64decode(secret[6:], validate=True)) >= 16
    except (binascii.Error, ValueError):
        return False


def sign(raw: bytes, *, secret: str, webhook_id: str, timestamp: int) -> str:
    key = base64.b64decode(secret[6:])
    signed = f"{webhook_id}.{timestamp}.".encode() + raw
    return "v1," + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()


def verify(
    raw: bytes,
    headers: Mapping[str, str],
    *,
    secret: str,
    tolerance: int = 300,
    now: float | None = None,
) -> bool:
    if not secret_is_valid(secret):
        return False
    lower = {k.lower(): v for k, v in headers.items()}
    webhook_id = lower.get("webhook-id", "")
    timestamp = lower.get("webhook-timestamp", "")
    signatures = lower.get("webhook-signature", "")
    if not webhook_id or not timestamp.isdigit() or not signatures:
        return False
    current = time.time() if now is None else now
    if abs(current - int(timestamp)) > tolerance:
        return False
    expected = sign(raw, secret=secret, webhook_id=webhook_id, timestamp=int(timestamp))
    return any(
        hmac.compare_digest(expected, candidate)
        for candidate in signatures.split(" ")
        if candidate.startswith("v1,")
    )
