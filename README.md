# keel-channels

**Experimental. Customer-operated. Not qualified for any regulated use.**

keel-channels is a small server you run in **your own cloud account** so your AI
agent can talk to people over:

- **phone calls** (SIP: your SIP trunk number → OpenAI GPT-Live),
- **browser voice** (microphone and speaker on a web page, OpenAI Realtime over WebRTC),
- **typed chat** (the same path, text only).

Every action the agent takes goes through [Keel](https://keelapi.com) first.
Keel decides (allow, hold for a person, or refuse) and keeps a record. The
agent's model never holds a Keel key and never calls a tool itself: this
server runs every tool, and only through Keel.

You run it. You hold your provider keys and your callers' audio. Keel never
hosts this server, never holds your provider keys, and never places, answers or
records your calls.

License: Apache-2.0.

---

## How it works

```text
phone:   caller → your SIP trunk → OpenAI GPT-Live ──signed webhook──▶ keel-channels
browser: person's browser ──SDP offer──▶ keel-channels ──▶ OpenAI Realtime
                         ◀──────────── audio / text go browser ↔ OpenAI directly

keel-channels, for every conversation:
  1. asks Keel to open a session (a realtime.session permit) — refused or unreachable → never answers
  2. answers the call / creates the provider session
  3. model asks for a tool → keel-channels calls Keel's managed MCP `:call` with the line's key
       allowed → tool runs, result goes back to the model
       held    → the person hears your "pending" line; once approved in Keel, it runs once
       refused → the person hears that nothing was done
  4. hang-up, time limit, error → the Keel session is ended, once
```

Audio and text never pass through this server, and never reach Keel.

## What Keel sees and does not see

| Keel sees | Keel never sees |
|---|---|
| that a session started and ended, on which line, with which model | audio, transcripts, what anyone said |
| each tool call: which tool on which of your MCP servers, its arguments, Keel's decision | caller phone numbers (the session subject is an opaque reference) |
| the line's budget for the session | your OpenAI key, webhook secret, page token |

Tool arguments do reach Keel, because Keel decides on them and passes them to
your MCP server. Design your tools so their arguments carry only what the
action needs.

A governed call proves that sessions and actions were checked. It does not
mean Keel controls what the model says.

## Before you start (the Keel side)

Do these in the Keel dashboard (one agent per line is the default):

1. **Create an agent** for each line and a **runtime key** for it (Connect).
2. **Register your MCP server(s)** and accept their tool schemas.
3. **Add a policy** that allows `realtime.session` for that agent. Without it,
   every call is hung up and every browser session is refused, which is the
   intended fail-closed behavior.
4. Add policy rules for your tools (allow, review, deny).

> **Today, Keel refuses tools from MCP servers it does not recognize.**
> Tools from servers Keel knows (for example the GitHub MCP server's
> `list_issues` and `create_issue`, used in the example config) work now.
> Support for your own custom tools, decided by your own policy, is being
> designed. Until then, a custom tool call is refused cleanly and the person
> is told nothing was done.

## Configure

Copy `examples/` to a folder of your own, then edit:

- `gateway-config.json` — lines, models, tools, budgets, limits. **No secrets.**
  Schema: [`gateway-config.schema.json`](gateway-config.schema.json).
- `instructions/*.md` — what each line's agent is told.
- `phone-routes.json` — which SIP URIs each phone line answers, and optionally
  which caller numbers it accepts. Stays on your server; never sent to Keel.

Check it (prints lines, tools, limits and which secrets are set, never their values):

```bash
keel-channels check-config --config ./config/gateway-config.json
```

### Rules the server enforces

- **Each line names the environment variable** holding its Keel key
  (`agent_key_secret`), never the key. Values that look like keys are refused.
- **Budget has no default.** `session_budget_micros` is required on every line.
- **A phone line will not answer until you write its opening line**: your own
  AI disclosure text, or the literal `"none"`. Placeholder text counts as not
  written. Keel gives no legal advice about what it should say.
- **Limits are shown, not hidden.** Defaults, all changeable per line:

  | Limit | Default |
  |---|---|
  | `max_conversation_seconds` | 600 |
  | `max_active_conversations` | 4 |
  | `max_tool_calls` (per conversation) | 32 |
  | `tool_timeout_seconds` | 75 |

- **Unknown config fields are refused**, so a typo cannot switch something off.
- **Tools the model asks for that are not in the line's config are refused**
  before Keel is asked.

### Secrets (your platform's secret store only)

| Name | Needed for |
|---|---|
| one per line, the name you put in `agent_key_secret` | that line's Keel agent key |
| `OPENAI_API_KEY` | all lines |
| `OPENAI_WEBHOOK_SECRET` | phone lines (from your OpenAI webhook settings) |
| `OPENAI_PROJECT_ID` | optional, phone call control |
| `KEEL_CHANNELS_PAGE_TOKEN` | browser lines with `"access": "page_token"` (16+ characters) |

## First run: setup mode

With no Keel key, or a key for a different project, or a key Keel refuses, the
server starts in **setup mode**: `/health` says so, every call is left
unanswered and every browser session is refused. A line leaves setup mode only
when Keel confirms its key belongs to an agent in the project named in your
config.

```bash
curl https://<your host>/health
```

## Deploy

Always deploy the image **by digest**. Updates are never automatic: you choose
when to change the digest.

### Fly.io (one command)

```bash
cp -r deploy/fly my-deploy && cp -r examples my-deploy/config
mv my-deploy/config/gateway-config.example.json my-deploy/config/gateway-config.json
mv my-deploy/config/phone-routes.example.json my-deploy/config/phone-routes.json   # and update phone_routes_file
cd my-deploy    # edit config/, fly.toml (app name, keep-awake URL) and the digest in Dockerfile
fly launch --copy-config --yes
fly secrets set OPENAI_API_KEY=... OPENAI_WEBHOOK_SECRET=... KEEL_LINE_SUPPORT_PHONE_KEY=...
```

It starts in setup mode, then leaves it when the secrets arrive. The template
suspends the machine when idle and, while a conversation is open, keeps it
awake (`KEEL_CHANNELS_KEEP_AWAKE_URL`), because phone audio never reaches the
machine and Fly cannot otherwise tell a call is in progress.

### Docker Compose

See [`deploy/compose/compose.yaml`](deploy/compose/compose.yaml). Put a TLS
proxy in front: OpenAI's webhook and browsers need a public `https` URL.

### Verify the image

```bash
cosign verify ghcr.io/keelapi/keel-channels@sha256:<digest> \
  --certificate-identity-regexp '^https://github.com/keelapi/keel-channels/.github/workflows/release.yml@refs/tags/v' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## Connect a phone line

See [docs/phone-line.md](docs/phone-line.md). In short: point your SIP trunk
number at your OpenAI project's SIP endpoint, and set your OpenAI webhook to
`https://<your host>/webhooks/openai/live`. Tested with AgentPhone as the SIP
trunk; any SIP trunk that can route to OpenAI SIP should work the same way, but
only AgentPhone has been tried.

Your phone obligations stay yours: recording consent, AI disclosure, caller
identity checks, number registration. Caller ID is a routing hint, never proof
of who is calling; if your agent must know who it is talking to, give it an
identity-check tool through your MCP server.

## Browser voice and chat

Open `https://<your host>/`. The small default page lists your browser lines.
Lines with `"access": "page_token"` ask for the page token; `"public"` lines do
not (anyone with the URL can start a session, up to the line's limits).

## Endpoints

| Path | What |
|---|---|
| `GET /health` | status, version, config digest, each line's state, agent and limits |
| `POST /webhooks/openai/live` | OpenAI's signed call webhook (phone lines) |
| `POST /browser-voice/{line_id}/session` | SDP offer in, SDP answer out |
| `POST /chat/{line_id}/session` | same, text only |
| `POST /{browser-voice,chat}/{line_id}/end` | end a browser conversation |
| `GET /lines`, `GET /` | browser line list and the default page |

## Development

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt -e ".[dev]"
.venv/bin/pytest
.venv/bin/python scripts/release_check.py
docker build -t keel-channels:local . && python3 deploy/compose/smoke/run_smoke.py   # container smoke test, fake Keel, no network out
```

Tests use fakes for Keel, OpenAI call control, the Realtime API and the
sideband socket. See [docs/LIVE_TESTING.md](docs/LIVE_TESTING.md) for what has
not been tried against the real services. To add a channel (email next), see
[docs/adding-a-channel.md](docs/adding-a-channel.md).

## Status

Version 0.1.0, experimental. Customer-operated: you run it, you are responsible
for how it is deployed and used. Not qualified for any regulated use.
Report security issues as described in [SECURITY.md](SECURITY.md).
