$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$exe = Join-Path $PSScriptRoot "dist\markizagent.exe"
if (-not (Test-Path $exe)) {
    throw "dist\markizagent.exe not found. Run build.ps1 first."
}

$makensis = $env:MAKENSIS
if (-not $makensis) {
    $cmd = Get-Command makensis.exe -ErrorAction SilentlyContinue
    if ($cmd) { $makensis = $cmd.Source }
}
if (-not $makensis -or -not (Test-Path $makensis)) {
    throw "makensis.exe not found. Install NSIS or set MAKENSIS to the full path of makensis.exe."
}

New-Item -ItemType Directory -Path (Join-Path $PSScriptRoot "dist") -Force | Out-Null
& $makensis /V2 /INPUTCHARSET UTF8 (Join-Path $PSScriptRoot "installer.nsi")
if ($LASTEXITCODE -ne 0) { throw "makensis failed with exit code $LASTEXITCODE" }

$setup = Join-Path $PSScriptRoot "dist\MarkizAgent-1.9.4-setup.exe"
if (-not (Test-Path $setup)) { throw "installer was not created" }
Get-Item $setup | Select-Object FullName, Length
