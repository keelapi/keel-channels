# Security

Please report security problems privately with GitHub's "Report a
vulnerability" button on this repository, not in a public issue.

Design rules this project keeps (tests cover each):

- The model never holds a Keel key; this server runs every tool, only through Keel.
- No Keel session, no answer: refused or unreachable Keel means the call is not answered.
- Unsigned or wrongly signed webhooks get `401` and open nothing.
- No secret, audio, transcript or caller number is sent to Keel.
- Setup mode refuses everything until a valid key for the configured project is present.
- Updates are never automatic; deploy by image digest.
