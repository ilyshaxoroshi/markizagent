$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

uv sync
uv pip install pyinstaller

pyinstaller --noconfirm --clean --onefile --name markizagent `
    --distpath "$PSScriptRoot\dist" `
    --workpath "$PSScriptRoot\build" `
    --specpath "$PSScriptRoot\build" `
    --add-data "$PSScriptRoot\markizagent\app.tcss;markizagent" `
    --hidden-import tkinter --hidden-import tkinter.filedialog `
    --collect-all textual `
    --copy-metadata textual --copy-metadata openai --copy-metadata rich `
    build_entry.py

Write-Host "Built dist\markizagent.exe"
