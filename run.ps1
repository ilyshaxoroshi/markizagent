# Launch MarkizAgent (creates the environment on first run)
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot
if (-not (Test-Path ".venv")) {
    Write-Host "Setting up MarkizAgent environment..." -ForegroundColor Magenta
    uv sync
}
uv run markizagent @args
