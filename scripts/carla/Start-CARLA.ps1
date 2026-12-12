param([string]$CarlaRoot=$env:CARLA_ROOT)
$ErrorActionPreference='Stop'
if (!(Test-Path (Join-Path $PSScriptRoot '.venv/Scripts/python.exe'))) {throw 'Run the Python setup in scripts/carla/README.md first.'}
if (!(Get-Process -Name CarlaUE4,CarlaUE4-Win64-Shipping -ErrorAction SilentlyContinue)) {
    if (!$CarlaRoot) {throw 'Set CARLA_ROOT to the extracted simulator directory.'}
    $exe=Get-Item -LiteralPath (Join-Path $CarlaRoot 'CarlaUE4.exe')
    Start-Process -FilePath $exe.FullName -WorkingDirectory $exe.DirectoryName -ArgumentList '-quality-level=Low','-windowed','-ResX=1280','-ResY=720','-carla-rpc-port=2000' -WindowStyle Normal
}
'Waiting for CARLA to send a simulation frame...'
& (Join-Path $PSScriptRoot '.venv/Scripts/python.exe') (Join-Path $PSScriptRoot 'wait_ready.py')
if ($LASTEXITCODE) {throw 'CARLA is not ready. Close any remaining CARLA instances before restarting.'}
'Right mouse button + WASD moves the spectator camera.'
