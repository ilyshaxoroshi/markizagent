$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw ".venv not found. Run uv sync first."
}

$flac = Join-Path $PSScriptRoot ".venv\Lib\site-packages\speech_recognition\flac-win32.exe"
if (-not (Test-Path $flac)) {
    throw "SpeechRecognition FLAC converter not found. Run uv sync first."
}

uv sync
uv pip install --python $python pyinstaller

& $python -m PyInstaller --noconfirm --clean --onefile --name markizagent `
    --distpath "$PSScriptRoot\dist" `
    --workpath "$PSScriptRoot\build" `
    --specpath "$PSScriptRoot\build" `
    --add-data "$PSScriptRoot\markizagent\app.tcss;markizagent" `
    --add-data "$PSScriptRoot\markizagent\web;markizagent\web" `
    --add-data "$flac;speech_recognition" `
    --hidden-import tkinter --hidden-import tkinter.filedialog `
    --hidden-import speech_recognition `
    --hidden-import speech_recognition.recognizers.google `
    --hidden-import vosk `
    --collect-all _sounddevice_data `
    --collect-all vosk `
    --collect-all textual `
    --copy-metadata textual --copy-metadata openai --copy-metadata rich `
    build_entry.py

if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed with exit code $LASTEXITCODE" }
Write-Host "Built dist\markizagent.exe"
