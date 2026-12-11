$ErrorActionPreference = "Stop"
$etlDir = "C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl"
$logDir = Join-Path $etlDir "logs"
$date = Get-Date -Format "yyyyMMdd"
New-Item -Force -ItemType Directory $logDir | Out-Null
Set-Location $etlDir
. (Join-Path $PSScriptRoot "lib_trading_day_guard.ps1")
Exit-IfNonTradingDay -Tag "rights-dip-loanbuy"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
# research.private.* lives at the repo root; scripts.* resolves from etl (cwd).
$env:PYTHONPATH = ".."

# rights-dip free-issue rebound loan buys (PLAN_FREE_LOAN P2).
# Starts 15:20 and waits internally: 15:21 close auction limit buy, 15:31 confirm, 16:00:30 after-market limit (close +1%), 19:58 cancel, 20:01 finalize. Exits immediately when there is no loan target.
# Same stderr handling as run-high52-order.ps1 (PS 5.1 + redirected native stderr).
$ErrorActionPreference = "Continue"
& ".venv\Scripts\python.exe" -m research.private.rights_issue.live.loan_buy `
  "--broker-url" "http://localhost:8001" `
  *> (Join-Path $logDir "rights-dip-loanbuy-$date.log")
$code = $LASTEXITCODE
$ErrorActionPreference = "Stop"

if ($code -ne 0) { exit 1 }
exit 0
