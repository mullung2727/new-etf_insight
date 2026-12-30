# toss-mirror

## Schedule

Schedule, timezone, Windows Task binding, legacy OpenClaw cron metadata, and
delivery live in `ops/batches/openclaw-cron.registry.json` (source of truth).
Do not duplicate them here.

## Purpose

Mirrors local watch signals as one-share orders on the Toss account.
The Windows Task starts 08:45 and the worker posts its own Discord summary.

Strategy rules and parameters are private (`research/private/`, gitignored) and
must not be copied into this repository.

## Guardrails

- The worker keeps its state per day and resumes open positions when started again.
- Never delete the day state file while a position is open.
- Signals stay on localhost UDP; the worker never places Kiwoom orders.

## Verification

Work from `C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl`.
Check `logs/toss-mirror-<YYYYMMDD>.log` and the Discord summary.
