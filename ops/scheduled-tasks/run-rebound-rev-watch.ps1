$ErrorActionPreference = "Stop"
$etlDir = "C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl"
$logDir = Join-Path $etlDir "logs"
$date = Get-Date -Format "yyyyMMdd"
New-Item -Force -ItemType Directory $logDir | Out-Null
Set-Location $etlDir
. (Join-Path $PSScriptRoot "lib_trading_day_guard.ps1")
Exit-IfNonTradingDay -Tag "rebound-rev-watch"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
# research.private.* lives at the repo root; scripts.* resolves from etl (cwd).
$env:PYTHONPATH = ".."

# rebound contrarian (rev) watch worker on the existing account broker (:8001).
# 08:40 candidates (rev_cand) -> waits for rebound order decision file (<=09:05) -> 0B watch 09:01-10:00 -> close by 10:10.
# LIVE ORDERS (user decision 2026-12-03: no shadow mode, 1,000,000 KRW cap per stock). Add "--dry-run" to stop live orders.
# 127.0.0.1, not localhost: Python requests tries ::1 first and wastes ~2s per call (broker binds IPv4 only).
$ErrorActionPreference = "Continue"
& ".venv\Scripts\python.exe" -m research.private.intraday_rebound.live.rev_watch `
  "--broker-url" "http://127.0.0.1:8001" `
  *>> (Join-Path $logDir "rebound-rev-watch-$date.log")
$code = $LASTEXITCODE
$ErrorActionPreference = "Stop"

if ($code -ne 0) { exit 1 }
exit 0
