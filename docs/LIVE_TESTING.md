# What has not been tested against the real services

Every test in `tests/` uses fakes. The code paths below came from earlier
working code but were changed or generalized here, or never ran end to end.
Each needs one live run before anyone relies on it.

| # | What | Why it needs a live run | Roughly |
|---|---|---|---|
| 1 | Phone call end to end (SIP trunk → OpenAI GPT-Live → webhook → Keel session → accept → tools → hang-up → session ended) | Same flow as before, new code; Keel metadata keys changed (`line_id`, `channel`) | 1–2 h, owner's phone and number |
| 2 | Opening line spoken first on a phone call | New: sent as a developer message after OpenAI confirms the session; wording and timing unverified | in #1 |
| 3 | Held tool on a call: pending line, approve in dashboard, resumed once, caller told | Resume now polls `GET /v1/permits/{id}` and re-calls `:call` with the same idempotency key (the browser path that worked), not the earlier phone workflow path | in #1, ~15 min |
| 4 | Browser voice: tools on the gateway's **sideband** socket (`wss://api.openai.com/v1/realtime?call_id=`) | Earlier working code ran tools from the browser; here the server runs them. Needs confirmation that function-call events arrive on the sideband and outputs sent there are used | ~1 h |
| 5 | Call id from the `Location` header of `POST /v1/realtime/calls` | Required to attach the sideband and hang up; refused if missing | in #4 |
| 6 | Typed chat over WebRTC data channel, text-only session | Same as #4 | in #4 |
| 7 | Revoking the line's key mid-call | Next tool fails closed, call hung up, end attempted once | ~15 min |
| 8 | Keel accepts the session permit and metadata as sent | Metadata must be content-free; keys chosen to pass Keel's rules but not yet sent to the real API | in #1 |
| 9 | Fly: `fly launch --copy-config`, volume creation, suspend + keep-awake during a call | Template is new | ~30 min, owner's Fly account |
| 10 | Docker image build and `docker compose up` | **Done locally 2026-12-01** with a fake Keel and no network out: `python3 deploy/compose/smoke/run_smoke.py` (19 checks). Not yet done: the published image, and compose against real Keel and OpenAI (items above) | — |
| 11 | Release workflow (sign by digest, SBOM, provenance), `cosign verify` | Draft only, not enabled | first release |
| 12 | A tool from a recognized MCP server (GitHub `list_issues` allowed; `create_issue` held for review) | Needs the customer's GitHub MCP server registered in Keel | in #1 or #4 |

Nothing in this list needs a keel-api change.
