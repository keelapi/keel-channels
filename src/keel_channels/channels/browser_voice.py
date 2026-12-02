"""Browser voice: a person talks to the agent from a web page (microphone + speaker).

See webrtc.py for the flow. Keel session first, then the OpenAI Realtime call.
"""

from .webrtc import WebRtcChannel


class BrowserVoiceChannel(WebRtcChannel):
    kind = "browser_voice"
    text_only = False
