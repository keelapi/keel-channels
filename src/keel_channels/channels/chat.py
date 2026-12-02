"""Typed chat: the same governed path as browser voice, with text in and text out.

The browser holds a text-only Realtime session over a WebRTC data channel (no
microphone). Keel opens a separate session per chat with ``modality: "text"``
and ``channel: "chat"``, so a project can allow chat with its own policy rule.
"""

from .webrtc import WebRtcChannel


class ChatChannel(WebRtcChannel):
    kind = "chat"
    text_only = True
