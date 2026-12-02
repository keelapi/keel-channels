# Connect a phone line

Experimental, customer-operated, not qualified.

Keel never places, answers or records your calls. Your SIP trunk and OpenAI
carry the audio; keel-channels only receives OpenAI's signed webhook and uses
call control (accept / hang up).

## Steps

1. **Number and SIP trunk.** Get a phone number from a SIP trunk provider and
   route it to your OpenAI project's SIP endpoint (see OpenAI's SIP docs for
   the address for your project). Tested with AgentPhone; other trunks are
   expected to work the same way but have not been tried.
2. **OpenAI webhook.** In your OpenAI project, add a webhook for incoming calls
   pointing at `https://<your host>/webhooks/openai/live`. Put its signing
   secret (`whsec_...`) in your platform secret store as `OPENAI_WEBHOOK_SECRET`.
3. **Routes file.** In `phone-routes.json`, list the SIP URI the call arrives at
   (the `To` URI OpenAI reports) under your line. Calls to any other URI are
   hung up. Optionally list `allowed_callers` (E.164 numbers); `null` means
   anyone may call. Caller ID is a routing filter, not identity.
4. **Opening line.** Write `opening_line` in the line config: what the agent
   says first, for example your AI disclosure. Or the literal `"none"`. Until
   it is written, the line does not answer.
5. **Keel policy.** The line's agent needs a policy that allows
   `realtime.session`. Without it every call is hung up unanswered.
6. Deploy, set secrets, check `/health` shows the line `ready`, then call.

## What happens on a call

1. Signature checked; unsigned or wrongly signed → `401`, nothing opened.
2. Line found from the `To` URI; caller filter applied if set.
3. Keel session opened with the line's key. Refused or unreachable → hang up.
4. Call accepted with your instructions, voice and tools.
5. OpenAI confirms the configuration; if it reports different tools or a
   different model, the call is hung up.
6. Opening line spoken. Tools run through Keel. Held tools: the caller hears
   your pending line; if approved while still on the line, the agent says the
   result.
7. Hang-up, time limit (default 600 s) or error → Keel session ended once.

If the server restarts mid-call, the call is not re-answered; on start it ends
any Keel session it had left open (marked failed).

## Your checks (not legal advice)

Recording and consent rules, AI disclosure rules, number registration and any
caller identity requirements are yours to decide and meet.
