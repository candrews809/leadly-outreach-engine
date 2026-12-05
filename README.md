# leadly-outreach-engine

The cold-email pipeline I built to sell [Leadly](https://github.com/candrews809/leadly-saas). It pulls prospects, filters them, sends in throttled batches, and tracks every reply, opt-out and bounce, with safety gates at each step.

## Pipeline

```
SalesHandy prospects ──> leadly_send.py (dry run) ──> review queue (human approves)
                                                         │
                                  leadly_send.py --send <approved queue> ──> SMTP
                                                         │
               inboxes ──> leadly_replies.py ──> replies / STOP / bounces logged
                                                         │
                               state_sync.py gate ──> halts if bounce rate > 5%
```

## Components

| File | What it does |
|---|---|
| `leadly_send.py` | Pulls prospects from SalesHandy, filters and de-duplicates them, and writes a review queue. Sends only with `--send` and only to addresses in an approved queue file. |
| `leadly_replies.py` | Reads the sending inboxes read-only and logs replies, STOP requests, auto-replies and bounces. Nothing is marked read, moved or deleted. |
| `state_sync.py` | Loads and dumps the SQLite send log, and `gate` stops sending if the bounce rate on real sends passes 5%. |
| `examples/workflows/` | The GitHub Actions workflows that run the pipeline on demand. Kept as examples here so they do not run in this repo. |

## Deliverability and compliance safeguards

- **Dry run by default.** Nothing sends without an explicit flag and an approved queue.
- **Daily cap of 125 sends**, in batches of 5 with a 12 to 15 minute pause between batches.
- **Opt-out in every email** ("Reply STOP"), and STOP replies are logged.
- **Bounce-rate gate** halts the pipeline above 5%.
- **Blocked domains and addresses** are never emailed.
- **A/B subject lines** to compare which message gets replies.

## Configuration

Credentials come from environment variables or a local `.env` (never committed): `SALESHANDY_API_KEY`, SMTP/IMAP credentials, `LEADLY_HOME`, and `LEADLY_BLOCKED_EMAILS` (comma-separated addresses to never contact).

The production send log (prospect data) is kept private and is not in this repository.

## Author

[Cole Andrews](https://github.com/candrews809)
