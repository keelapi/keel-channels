"""Command line: ``keel-channels serve`` and ``keel-channels check-config``."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading

from . import __version__
from .config import ConfigError, load_config

DEFAULT_CONFIG = "/config/gateway-config.json"


def _check(args: argparse.Namespace) -> int:
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"config refused: {exc}", file=sys.stderr)
        return 2
    print(f"keel-channels {__version__}")
    print(f"config digest: {config.digest}")
    print(f"Keel: {config.keel_api_url}  project: {config.project_id}")
    for line in config.lines:
        view = line.public_view()
        present = "present" if os.environ.get(line.agent_key_secret) else "NOT SET"
        print(f"\nline {line.line_id} ({line.kind}, {line.provider}, model {line.model})")
        print(f"  Keel key secret {line.agent_key_secret}: {present}")
        print(f"  budget per conversation: {line.session_budget_micros} micro-dollars")
        print(f"  limits: {json.dumps(view['limits'])}")
        print(f"  tools ({len(line.tools)}): " + ", ".join(f"{t.name} -> {t.server}/{t.tool}" for t in line.tools))
        print(f"  opening line: {view['opening_line']}")
        if line.kind == "phone_sip":
            print(f"  answers: {', '.join(line.to_uris) or 'NO ROUTE'}")
            print(f"  callers: {'anyone' if line.allowed_callers is None else str(len(line.allowed_callers)) + ' listed'}")
        if line.blocked_reason:
            print(f"  BLOCKED: {line.blocked_reason}")
    needed = {"OPENAI_API_KEY"}
    if any(l.kind == "phone_sip" for l in config.lines):
        needed.add("OPENAI_WEBHOOK_SECRET")
    if any(l.access == "page_token" for l in config.lines):
        needed.add("KEEL_CHANNELS_PAGE_TOKEN")
    print("\nother secrets: " + ", ".join(f"{n} {'present' if os.environ.get(n) else 'NOT SET'}" for n in sorted(needed)))
    return 0


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .app import build_app, keep_awake
    from .core import Gateway

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"config refused: {exc}", file=sys.stderr)
        return 2
    gateway = Gateway(config, state_dir=args.state_dir)
    app = build_app(gateway, os.environ)
    stop = threading.Event()
    origin = os.environ.get("KEEL_CHANNELS_KEEP_AWAKE_URL", "").strip()
    if origin:
        threading.Thread(target=keep_awake, args=(gateway, origin, stop), daemon=True).start()
    logging.getLogger("keel_channels").info(
        "starting version=%s status=%s config=%s", __version__,
        "setup_mode" if gateway.setup_mode else "ready", config.digest,
    )

    def _term(*_: object) -> None:
        stop.set()
        gateway.shutdown()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _term)
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info", proxy_headers=True,
                    server_header=False)
    finally:
        stop.set()
        gateway.shutdown()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="keel-channels")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "check-config"):
        p = sub.add_parser(name)
        p.add_argument("--config", default=os.environ.get("KEEL_CHANNELS_CONFIG", DEFAULT_CONFIG))
        if name == "serve":
            p.add_argument("--host", default="0.0.0.0")
            p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
            p.add_argument("--state-dir", default=os.environ.get("KEEL_CHANNELS_STATE_DIR", "/data"))
    args = parser.parse_args(argv)
    return _serve(args) if args.command == "serve" else _check(args)


if __name__ == "__main__":
    sys.exit(main())
