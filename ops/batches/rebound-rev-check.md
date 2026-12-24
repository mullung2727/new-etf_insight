# rebound-rev-check

## Schedule

Schedule, timezone, Windows Task binding, legacy OpenClaw cron metadata, and
delivery live in `ops/batches/openclaw-cron.registry.json` (source of truth).
Do not duplicate them here.

## Purpose

Morning check that the rebound rev watch worker actually started watching for
the day. It looks for the worker's same-day start marker file; if the marker is
missing, it posts an alert and restarts the worker task once. It never places
orders itself. If the worker already started, the worker refuses the rerun, so
there are no duplicate orders.

Strategy rules and parameters are private (`research/private/`, gitignored) and
must not be copied into this repository.

## Guardrails

- Never places orders. Restart is limited to one retry of the worker task.
- Do not run tests or dry-runs of the rebound batches on a trading morning.
- Do not modify `rebound_positions` manually.

## Verification

Work from `C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl`.
Check `logs/rebound-rev-check-<YYYYMMDD>.log` and the Discord summary.
