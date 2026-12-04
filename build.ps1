$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw ".venv not found. Run uv sync first."
}

uv sync
uv pip install --python $python pyinstaller

& $python -m PyInstaller --noconfirm --clean --onefile --name markizagent `
    --distpath "$PSScriptRoot\dist" `
    --workpath "$PSScriptRoot\build" `
    --specpath "$PSScriptRoot\build" `
    --add-data "$PSScriptRoot\markizagent\app.tcss;markizagent" `
    --hidden-import tkinter --hidden-import tkinter.filedialog `
    --collect-all textual `
    --copy-metadata textual --copy-metadata openai --copy-metadata rich `
    build_entry.py

if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }
Write-Host "Built dist\markizagent.exe"
