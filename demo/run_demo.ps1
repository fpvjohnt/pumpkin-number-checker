# Runs the Pumpkin Labs number checker end to end in a visible terminal.
# Used for the screen-recorded demo. Run from the project root:
#   powershell -ExecutionPolicy Bypass -File demo\run_demo.ps1
param(
    [string]$Project = "pumpkin-labs-516794"
)

$ErrorActionPreference = "Continue"
Set-Location (Split-Path $PSScriptRoot -Parent)
$python = ".\.venv\Scripts\python.exe"

function Show-Banner($text) {
    Write-Host ""
    Write-Host ("=" * 78) -ForegroundColor DarkYellow
    Write-Host ("  " + $text) -ForegroundColor Yellow
    Write-Host ("=" * 78) -ForegroundColor DarkYellow
    Write-Host ""
}

Show-Banner "PUMPKIN LABS NUMBER CHECKER  -  every number is checked two ways against the raw data"
Write-Host "Source table: bigquery-public-data.austin_bikeshare.bikeshare_trips (2017)"
Start-Sleep -Seconds 4

Show-Banner "1. Check two dashboard numbers: one true, one planted wrong"
& $python examples\demo.py --project $Project
Start-Sleep -Seconds 8

Show-Banner "2. Check the four numbers from the real Looker Studio report"
& $python check_batch.py examples\looker_studio_2017.json --project $Project --summary-only
Start-Sleep -Seconds 8

Show-Banner "3. Scan the table for silent mistakes before anyone builds a dashboard"
& $python scan_table.py bigquery-public-data.austin_bikeshare.bikeshare_trips --where "EXTRACT(YEAR FROM start_time) = 2017" --project $Project
Start-Sleep -Seconds 4

Show-Banner "Done. Numbers you can trust, because they were counted twice."
