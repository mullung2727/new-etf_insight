# vi-watch

## Schedule

Schedule, timezone, Windows Task binding, legacy OpenClaw cron metadata, and
delivery live in `ops/batches/openclaw-cron.registry.json` (source of truth).
Do not duplicate them here.

## Purpose

Orders on the existing account broker (:8001), market data from :8002.
The Windows Task starts 08:50 and the worker posts its own Discord summary.

Strategy rules and parameters are private (`research/private/`, gitignored) and
must not be copied into this repository.

## Guardrails

- The worker keeps its state per day and resumes open positions when started again.
- Never delete the day state file while a position is open.

## Verification

Work from `C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl`.
Check `logs/vi-watch-<YYYYMMDD>.log` and the Discord summary.
