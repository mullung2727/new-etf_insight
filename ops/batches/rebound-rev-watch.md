# rebound-rev-watch

## Schedule

Schedule, timezone, Windows Task binding, legacy OpenClaw cron metadata, and
delivery live in `ops/batches/openclaw-cron.registry.json` (source of truth).
Do not duplicate them here.

## Purpose

Intraday watch worker for an additional entry type of the private rebound
strategy on the existing account broker (`http://localhost:8001`). The Windows
Task starts 08:40, builds the day's candidate file, waits for the rebound order
batch's decision file, then watches realtime trades (0B) in the morning session
and exits its positions by mid-morning. It posts its own Discord summary.

Strategy rules and parameters are private (`research/private/`, gitignored) and
must not be copied into this repository.

## Guardrails

- Live orders. Add `--dry-run` in the runner to stop live orders, or set
  `enabled` to `false` in the private config (stops the whole rebound strategy).
- Do not rerun the worker to "retry". The per-day marker file is created the
  moment watching starts, so a rerun is allowed only if the worker died before
  that (no duplicate orders).
- Do not run tests or dry-runs of the rebound batches on a trading morning.
- Do not modify `rebound_positions` manually.

## Verification

Work from `C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl`.
Check `logs/rebound-rev-watch-<YYYYMMDD>.log` and the Discord summary.
