# Adding a channel (for example email)

A channel is a plug-in in `src/keel_channels/channels/`. The core
(`core.py`) is shared and channel-independent. Every channel must:

1. Call `gateway.open_conversation(line_id, transport=...)` **before** it
   answers anything or creates anything at a provider. If it raises
   `Refused`, give up (do not answer, do not reply).
2. Pass every tool call the model makes to `conversation.run_tool(call_id,
   name, arguments_json)` and give the returned output to the model, unchanged.
   Never run a tool any other way.
3. Deliver `conversation.pop_notices()` to the model (results of held tools
   that were approved or refused).
4. Set `conversation.hangup` so the core can stop the conversation (time limit,
   revoked key), and call `conversation.end(failed=..., cause=...)` when the
   conversation is over. `end` is idempotent.
5. Add the kind to `config.KINDS`, its fields to the config checker and the
   schema, and mount its routes in `app.py`.

For email: open a conversation on the first inbound message of a thread,
verify the inbound webhook's signature like `phone_sip.py` does, run the
model's tool calls through `run_tool`, send the reply from your own mail
provider, and end the conversation after a quiet period or a closing message.
The Keel session permit should say `channel: "email"` and `modality: "text"` so
a project can write a separate policy rule for email.
