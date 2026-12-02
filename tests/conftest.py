from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))

from fakes import FakeKeel, FakeOpenAI, FakeSocket, Log, connector, env, phone_line, web_line, write_config, TO_URI  # noqa: E402

from keel_channels.app import build_app  # noqa: E402
from keel_channels.channels import BrowserVoiceChannel, ChatChannel, PhoneSipChannel  # noqa: E402
from keel_channels.channels.base import run_sideband  # noqa: E402
from keel_channels.config import load_config  # noqa: E402
from keel_channels.core import Gateway  # noqa: E402
from keel_channels.providers import LiveSipProvider, RealtimeProvider  # noqa: E402


class Harness:
    """A gateway wired to fake Keel and fake OpenAI, with real providers and channels."""

    def __init__(self, tmp: Path, *, lines: list[dict[str, Any]] | None = None,
                 routes: dict[str, Any] | None = None, environ: dict[str, str] | None = None,
                 keel: FakeKeel | None = None, state_dir: Path | None = None):
        self.tmp = tmp
        self.log = Log()
        self.keel = keel or FakeKeel(self.log)
        self.keel.log = self.log
        self.openai = FakeOpenAI(self.log)
        self.sockets: list[FakeSocket] = []
        lines = lines if lines is not None else [phone_line(), web_line(), web_line("chat")]
        if routes is None and any(l["kind"] == "phone_sip" for l in lines):
            routes = {"support-phone": {"to_uris": [TO_URI]}}
        self.config = load_config(write_config(tmp, lines=lines, routes=routes))
        self.env = environ if environ is not None else env()
        self.gateway = Gateway(self.config, self.env, keel_transport=self.keel.transport(),
                               start_threads=False, state_dir=state_dir)
        connect = connector(self.log, self.sockets)
        live = LiveSipProvider(api_key=self.env.get("OPENAI_API_KEY", "x"), transport=self.openai.transport(), connector=connect)
        rtc = RealtimeProvider(api_key=self.env.get("OPENAI_API_KEY", "x"), transport=self.openai.transport(), connector=connect)
        self.phone = PhoneSipChannel(self.gateway, self.env, provider=live if self.env.get("OPENAI_API_KEY") else None,
                                     start_workers=False)
        self.browser = BrowserVoiceChannel(self.gateway, self.env, provider=rtc if self.env.get("OPENAI_API_KEY") else None,
                                           start_workers=False)
        self.chat = ChatChannel(self.gateway, self.env, provider=rtc if self.env.get("OPENAI_API_KEY") else None,
                                start_workers=False)
        self.app = build_app(self.gateway, self.env, phone=self.phone, browser=self.browser, chat=self.chat)
        self.client = TestClient(self.app)
        self.threads: list[threading.Thread] = []

    # Run a conversation's sideband loop the way the channel would.
    def run(self, channel: Any, *, background: bool = False) -> Any:
        assert channel.workers, "no conversation was started"
        cid, (conv, sock, kwargs) = list(channel.workers.items())[-1]
        provider = channel.provider
        if background:
            t = threading.Thread(target=run_sideband, args=(conv, sock, provider), kwargs={**kwargs, "poll_seconds": 0.01}, daemon=True)
            t.start()
            self.threads.append(t)
            return conv, sock, t
        return conv, sock, run_sideband(conv, sock, provider, **kwargs, poll_seconds=0.01)

    def wait(self, predicate: Any, timeout: float = 3.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError("condition not reached")


@pytest.fixture
def harness(tmp_path: Path):
    made: list[Harness] = []

    def make(**kw: Any) -> Harness:
        h = Harness(tmp_path, **kw)
        made.append(h)
        return h

    yield make
    for h in made:
        for sock in h.sockets:
            sock.hang_up()
        for t in h.threads:
            t.join(timeout=2)
