$ErrorActionPreference = "Stop"
$etlDir = "C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl"
$logDir = Join-Path $etlDir "logs"
$date = Get-Date -Format "yyyyMMdd"
New-Item -Force -ItemType Directory $logDir | Out-Null
Set-Location $etlDir
. (Join-Path $PSScriptRoot "lib_trading_day_guard.ps1")
Exit-IfNonTradingDay -Tag "rebound-rev-check"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
# research.private.* lives at the repo root; scripts.* resolves from etl (cwd).
$env:PYTHONPATH = ".."

# rebound contrarian (rev) watch-start check on the existing account broker (:8001).
# 09:01: verifies the rev watch worker actually started watching; alerts and restarts it once if missing.
# Never places orders itself.
# 127.0.0.1, not localhost: Python requests tries ::1 first and wastes ~2s per call (broker binds IPv4 only).
$ErrorActionPreference = "Continue"
& ".venv\Scripts\python.exe" -m research.private.intraday_rebound.live.rev_check `
  "--broker-url" "http://127.0.0.1:8001" `
  *>> (Join-Path $logDir "rebound-rev-check-$date.log")
$code = $LASTEXITCODE
$ErrorActionPreference = "Stop"

if ($code -ne 0) { exit 1 }
exit 0
