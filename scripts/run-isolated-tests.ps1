$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$pythonExe = Join-Path $projectRoot 'services\api\.venv\Scripts\python.exe'
if (!(Test-Path $pythonExe)) { $pythonExe = 'python' }
& $pythonExe (Join-Path $PSScriptRoot 'run_isolated_tests.py') @args
exit $LASTEXITCODE
