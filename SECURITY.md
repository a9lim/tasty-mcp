# Security policy

## Threat model

tasty-mcp lets an LLM agent place real-money trades. The threat model
is dominated by:

1. **Agent misbehavior** (the agent decides to YOLO the account into a
   single position). Mitigation: total-max-loss cap, allow-gate,
   shape blocklist, rate-limit bucket.
2. **Prompt injection** (data the agent reads tells it to place
   adversarial trades). Mitigation: same as above. Read tools
   (`tasty_info`, `margin`, `tasty_history`) cannot place trades; the
   write tools always go through the gate.
3. **Credential leakage**. Mitigation: TOML config is mode 0600;
   credentials can be supplied via env vars instead. Notification
   bridge falls open on failure but never logs credentials.

## What this tool does NOT do

* No password / 2FA flow — OAuth personal-grant only. The refresh
  token is the long-lived secret.
* No multi-account routing — single-account-per-config by design.
* No portfolio rebalancing or strategy logic. The agent decides what
  to trade; this server only enforces the cap.
* No fault-tolerance during broker outages mid-order. If the session
  dies while placing, the next call's state-fetch is the recovery
  mechanism.

## Reporting a vulnerability

Email `mx@a9l.im` with details. I'll acknowledge within a few days and
publish a fix + advisory.

For non-urgent issues feel free to open a public issue.

## Hard rules in code

The hard rules in `CLAUDE.md` ("Hard rules" section) are not
suggestions. They exist because each one was learned the hard way.
Changes to the safety layer require explicit operator sign-off.
