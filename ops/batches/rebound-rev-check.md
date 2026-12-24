# rebound-rev-check

## Schedule

Schedule, timezone, Windows Task binding, legacy OpenClaw cron metadata, and
delivery live in `ops/batches/openclaw-cron.registry.json` (source of truth).
Do not duplicate them here.

## Purpose

Morning check that the rebound rev watch worker actually started watching for
the day. It reads the broker realtime subscription count and posts an alert
only. It never restarts the worker and never places orders itself.

Strategy rules and parameters are private (`research/private/`, gitignored) and
must not be copied into this repository.

## Guardrails

- Alert only. Never restarts the worker and never places orders.
- Do not run tests or dry-runs of the rebound batches on a trading morning.
- Do not modify `rebound_positions` manually.

## Verification

Work from `C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl`.
Check `logs/rebound-rev-check-<YYYYMMDD>.log` and the Discord summary.
