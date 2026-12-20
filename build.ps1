$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

python -m venv .venv
if ($LASTEXITCODE -ne 0) { throw 'Failed to create Python environment.' }

$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
& $python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw 'Failed to install build dependencies.' }

& $python -m PyInstaller --clean --noconfirm --onefile --windowed --noupx --name HELIOS-Save-Collector scripts/save_tool_gui.py
if ($LASTEXITCODE -ne 0) { throw 'Failed to package the collector.' }

Get-FileHash -LiteralPath 'dist\HELIOS-Save-Collector.exe' -Algorithm SHA256
