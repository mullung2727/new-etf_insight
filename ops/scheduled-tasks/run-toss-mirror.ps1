$ErrorActionPreference = "Stop"
$etlDir = "C:\Users\mullu\.openclaw\workspace\etl\new-etf_insight\etl"
$logDir = Join-Path $etlDir "logs"
$date = Get-Date -Format "yyyyMMdd"
New-Item -Force -ItemType Directory $logDir | Out-Null
Set-Location $etlDir
. (Join-Path $PSScriptRoot "lib_trading_day_guard.ps1")
Exit-IfNonTradingDay -Tag "toss-mirror"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONPATH = "..;."
$ErrorActionPreference = "Continue"
& ".venv\Scripts\python.exe" -m research.private.toss_mirror.mirror `
  *>> (Join-Path $logDir "toss-mirror-$date.log")
$code = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($code -ne 0) { exit 1 }
exit 0
