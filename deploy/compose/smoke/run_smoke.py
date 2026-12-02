"""Container smoke test for a keel-channels image. No real keys, no real calls.

    python3 deploy/compose/smoke/run_smoke.py [image]      # default keel-channels:local

Starts the image under Docker Compose next to a fake Keel, on a network with
no route out, then checks:
  - the image runs as a non-root user
  - /health turns ready with the config from gateway-config.json, and shows no secret
  - the container cannot reach the outside world
  - a signed phone webhook opens a Keel session first, and when the call cannot
    be answered (no network) that session is ended once, as failed
  - an unsigned webhook and a browser request without the page token are refused
  - the server refuses to start with a missing or bad config
Fake keys and the run folder are generated per run and never committed.
"""

from __future__ import annotations

import base64
import json
import secrets
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
RUN = HERE / ".run"
PROJECT = "keel-channels-smoke"
COMPOSE = ["docker", "compose", "-p", PROJECT, "-f", str(HERE / "compose.smoke.yaml")]
TO_URI = "sip:+15550100@sip.example.net"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}{('  — ' + detail) if detail else ''}", flush=True)


def sh(cmd: list[str], env: dict | None = None, timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)


def inside(code: str) -> subprocess.CompletedProcess:
    return sh(COMPOSE + ["exec", "-T", "keel-channels", "python", "-c", code], env=ENV)


def fake_log() -> list[dict]:
    r = inside("import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9000/_log').read().decode())")
    return json.loads(r.stdout or "[]")


def write_config(folder: Path, project_id: str, **edits) -> None:
    if folder.exists():
        shutil.rmtree(folder)
    shutil.copytree(REPO / "examples", folder)
    (folder / "gateway-config.example.json").rename(folder / "gateway-config.json")
    (folder / "phone-routes.example.json").rename(folder / "phone-routes.json")
    config = json.loads((folder / "gateway-config.json").read_text())
    config.update(keel_api_url="http://127.0.0.1:9000", project_id=project_id,
                  phone_routes_file="phone-routes.json")
    for key, value in edits.items():
        if callable(value):
            value(config)
        else:
            config[key] = value
    (folder / "gateway-config.json").write_text(json.dumps(config, indent=2))


def bad_config(name: str, image: str, project_id: str, expect: str, raw: str | None = None, **edits) -> None:
    folder = RUN / ("bad-" + name)
    write_config(folder, project_id, **edits)
    if name == "missing":
        (folder / "gateway-config.json").unlink()
    if raw is not None:
        (folder / "gateway-config.json").write_text(raw)
    r = sh(["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp",
            "--tmpfs", "/data:uid=10001", "-v", f"{folder}:/config:ro", image, "serve"], timeout=60)
    ok = r.returncode == 2 and "config refused" in r.stderr and expect in r.stderr
    check(f"refuses to start: {name.replace('-', ' ')}", ok,
          f"exit {r.returncode}: {r.stderr.strip().splitlines()[-1] if r.stderr.strip() else '(no output)'}")


def main() -> int:
    global ENV
    image = sys.argv[1] if len(sys.argv) > 1 else "keel-channels:local"
    if RUN.exists():
        shutil.rmtree(RUN)
    RUN.mkdir()
    project_id = str(uuid.uuid4())
    write_config(RUN / "config", project_id)
    fake = {
        "KEEL_LINE_SUPPORT_PHONE_KEY": "fake-smoke-keel-key-" + secrets.token_hex(8),
        "KEEL_LINE_WEB_VOICE_KEY": "fake-smoke-keel-key-" + secrets.token_hex(8),
        "KEEL_LINE_WEB_CHAT_KEY": "fake-smoke-keel-key-" + secrets.token_hex(8),
        "OPENAI_API_KEY": "fake-smoke-openai-" + secrets.token_hex(8),
        "OPENAI_WEBHOOK_SECRET": "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode(),
        "KEEL_CHANNELS_PAGE_TOKEN": secrets.token_hex(16),
    }
    (RUN / "env").write_text("".join(f"{k}={v}\n" for k, v in fake.items()))
    import os
    ENV = dict(os.environ, KEEL_CHANNELS_IMAGE=image, FAKE_KEEL_PROJECT_ID=project_id, SMOKE_RUN_DIR=str(RUN))

    r = sh(["docker", "image", "inspect", image, "--format", "{{.Config.User}} {{.Size}}"])
    user, size = (r.stdout.split() + ["?", "0"])[:2]
    check("image user is non-root", user not in ("", "0", "root", "0:0"), f"User={user}")
    print(f"      image size: {int(size) / 1e6:.0f} MB")

    try:
        up = sh(COMPOSE + ["up", "-d", "--wait", "--wait-timeout", "90"], env=ENV, timeout=150)
        check("compose up, health check passes", up.returncode == 0, up.stderr.strip().splitlines()[-1] if up.returncode else "")
        if up.returncode != 0:
            print(sh(COMPOSE + ["logs"], env=ENV).stdout[-3000:])
            return 1

        r = inside("import os, urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read().decode())")
        health = json.loads(r.stdout)
        states = {l["line_id"]: l["state"] for l in health["lines"]}
        check("config loaded from gateway-config.json", set(states) == {"support-phone", "web-voice", "web-chat"}
              and health.get("config_digest", "").startswith("sha256:"), f"lines {states}")
        check("health shows no secret value", not any(v in r.stdout for v in fake.values()))

        r = inside("import socket\ntry:\n socket.create_connection(('1.1.1.1', 443), timeout=3); print('open')\n"
                   "except OSError: print('sealed')")
        check("container has no route out (no real provider reachable)", r.stdout.strip() == "sealed", r.stdout.strip())

        r = inside("import os; print(os.getuid())")
        check("process runs as uid 10001", r.stdout.strip() == "10001", r.stdout.strip())

        before = len(fake_log())
        webhook = (
            "import json, os, time, uuid, urllib.request\n"
            "from keel_channels import webhooks\n"
            "ts = int(time.time())\n"
            "event = {'id': 'evt_' + uuid.uuid4().hex, 'type': 'live.call.incoming', 'created_at': ts, 'data': {\n"
            "  'session_id': 'live_smoke1', 'sip_headers': [\n"
            "    {'name': 'From', 'value': '\"Caller\" <sip:+15550199@carrier.example>;tag=a'},\n"
            f"    {{'name': 'To', 'value': '<{TO_URI}>'}}]}}}}\n"
            "raw = json.dumps(event).encode(); wid = 'wh_' + uuid.uuid4().hex\n"
            "h = {'webhook-id': wid, 'webhook-timestamp': str(ts), 'content-type': 'application/json'}\n"
            "if SIGN: h['webhook-signature'] = webhooks.sign(raw, secret=os.environ['OPENAI_WEBHOOK_SECRET'], webhook_id=wid, timestamp=ts)\n"
            "req = urllib.request.Request('http://127.0.0.1:8080/webhooks/openai/live', data=raw, headers=h, method='POST')\n"
            "try:\n  r = urllib.request.urlopen(req); print(r.status, r.read().decode())\n"
            "except urllib.error.HTTPError as e:\n  print(e.code, e.read().decode())\n"
        )
        r = inside("SIGN = False\n" + webhook)
        time.sleep(1)
        opened = [e for e in fake_log()[before:] if e["path"] == "/v1/sessions"]
        check("unsigned webhook refused, no Keel session", not r.stdout.startswith("200") and not opened, r.stdout.strip()[:80])

        before = len(fake_log())
        r = inside("SIGN = True\n" + webhook)
        answered = r.stdout.strip()
        log: list[dict] = []
        for _ in range(30):
            log = fake_log()[before:]
            if any(e["path"].endswith("/end") for e in log):
                break
            time.sleep(1)
        paths = [e["path"] for e in log]
        opened_first = paths[:1] == ["/v1/sessions"]
        ends = [e for e in log if e["path"].endswith("/end")]
        check("signed call: Keel session opened before answering", opened_first, f"webhook -> {answered[:60]}; Keel calls {paths}")
        check("call could not be answered (no network): session ended once, failed",
              len(ends) == 1 and ends[0]["failed"] is True, f"{len(ends)} end(s)")
        all_log = fake_log()
        check("every Keel request had a bearer key; writes had timestamp+nonce",
              all(e["bearer"] for e in all_log) and all(e["fresh"] for e in all_log if e["method"] == "POST"),
              f"{len(all_log)} requests")

        r = inside("import urllib.request\nreq = urllib.request.Request('http://127.0.0.1:8080/browser-voice/web-voice/session', "
                   "data=b'v=0\\r\\n', method='POST')\ntry:\n urllib.request.urlopen(req); print(200)\n"
                   "except urllib.error.HTTPError as e:\n print(e.code)")
        check("browser session without page token refused", r.stdout.strip() in ("401", "403"), r.stdout.strip())

        logs = sh(COMPOSE + ["logs", "keel-channels"], env=ENV).stdout
        check("server logs carry no secret value", not any(v in logs for v in fake.values()))
    finally:
        sh(COMPOSE + ["down", "-v"], env=ENV)

    def drop_budget(c):
        del c["lines"][0]["session_budget_micros"]

    def unknown_line_field(c):
        c["lines"][0]["record_audio"] = True

    def key_in_config(c):
        c["lines"][0]["agent_key_secret"] = "sk-proj-" + "A" * 40

    bad_config("missing", image, project_id, "")
    bad_config("not-json", image, project_id, "", raw="{")
    bad_config("unknown-top-level-field", image, project_id, "", audio_upload_url="https://example.com")
    for name, fn, expect in (("unknown-line-field", unknown_line_field, ""),
                             ("no-budget", drop_budget, "session_budget_micros"),
                             ("key-pasted-into-config", key_in_config, "")):
        bad_config(name, image, project_id, expect, _=fn)
    bad_config("plain-http-keel-url", image, project_id, "keel_api_url", keel_api_url="http://keel.example.com")

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed" + (f"; failed: {failed}" if failed else ""))
    return 1 if failed else 0


ENV: dict = {}

if __name__ == "__main__":
    sys.exit(main())
