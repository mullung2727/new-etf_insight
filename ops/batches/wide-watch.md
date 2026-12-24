# wide-watch

## Schedule

Schedule, timezone, Windows Task binding, legacy OpenClaw cron metadata, and
delivery live in `ops/batches/openclaw-cron.registry.json` (source of truth).
Do not duplicate them here.

## Purpose

Intraday watch worker on the HIGH52 account broker (`http://localhost:8002`).
The Windows Task starts 08:45 and the worker posts its own Discord summary.

Strategy rules and parameters are private (`research/private/`, gitignored) and
must not be copied into this repository.

## Guardrails

- Do not rerun the worker to "retry". Check the log and the Discord summary first.

## Verification

Work from `C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl`.
Check `logs/wide-watch-<YYYYMMDD>.log` and the Discord summary.
