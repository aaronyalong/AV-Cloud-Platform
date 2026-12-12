$ErrorActionPreference='Stop'
$python=Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
& $python -u (Join-Path $PSScriptRoot 'local_agent.py') --api http://127.0.0.1:8000 --vehicle carla-01
