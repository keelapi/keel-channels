# Changelog

## 0.1.0 (unreleased)

First experimental version: phone (OpenAI GPT-Live over SIP), browser voice
and typed chat (OpenAI Realtime over WebRTC); Keel session before every
conversation; tools only through Keel managed MCP `:call`; hold for review and
resume once; setup mode; opening-line gate; visible limits; restart
reconciliation; Fly and Docker Compose templates. Not yet tested against the
live services (see docs/LIVE_TESTING.md).

Workflows pin every action to a full commit and pass values to shell steps
through the environment; a test checks this.
