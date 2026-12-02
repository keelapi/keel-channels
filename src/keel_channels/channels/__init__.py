"""Channel plug-ins. Each turns an outside conversation into a core Conversation."""

from .browser_voice import BrowserVoiceChannel
from .chat import ChatChannel
from .phone_sip import PhoneSipChannel

__all__ = ["BrowserVoiceChannel", "ChatChannel", "PhoneSipChannel"]
