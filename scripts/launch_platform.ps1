$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root 'var\logs'
if (!(Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

function Test-LocalPort([int]$Port) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne(250, $false)
        if ($ok -and $client.Connected) {
            $client.EndConnect($iar)
            $client.Close()
            return $true
        }
        $client.Close()
    } catch {}
    return $false
}

# 1. Start local PostgreSQL (127.0.0.1:55432) if not already listening
if (!(Test-LocalPort 55432)) {
    $setupScript = Join-Path $root 'scripts\setup.ps1'
    if (Test-Path $setupScript) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $setupScript | Out-Null
    }
}

# 2. Start Backend API (127.0.0.1:8000) if not already listening
if (!(Test-LocalPort 8000)) {
    $pyExe = Join-Path $root 'services\api\.venv\Scripts\python.exe'
    $apiDir = Join-Path $root 'services\api'
    $apiLogOut = Join-Path $logDir 'api-launcher.out.log'
    $apiLogErr = Join-Path $logDir 'api-launcher.err.log'
    $env:PYTHONPATH = $apiDir
    Start-Process -FilePath $pyExe `
        -ArgumentList '-m', 'uvicorn', 'app.main:app', '--app-dir', $apiDir, '--host', '127.0.0.1', '--port', '8000' `
        -WorkingDirectory $root `
        -WindowStyle Hidden `
        -RedirectStandardOutput $apiLogOut `
        -RedirectStandardError $apiLogErr | Out-Null
}

# 3. Start Frontend Web (127.0.0.1:5173) if not already listening
if (!(Test-LocalPort 5173)) {
    $webDir = Join-Path $root 'apps\web'
    $webLogOut = Join-Path $logDir 'web-launcher.out.log'
    $webLogErr = Join-Path $logDir 'web-launcher.err.log'
    Start-Process -FilePath 'cmd.exe' `
        -ArgumentList '/c', 'npm.cmd run dev -- --host 127.0.0.1 --port 5173' `
        -WorkingDirectory $webDir `
        -WindowStyle Hidden `
        -RedirectStandardOutput $webLogOut `
        -RedirectStandardError $webLogErr | Out-Null
}

# 4. Wait briefly for backend & frontend to become ready (up to 25s)
$deadline = (Get-Date).AddSeconds(25)
while ((Get-Date) -lt $deadline) {
    $apiReady = Test-LocalPort 8000
    $webReady = Test-LocalPort 5173
    if ($apiReady -and $webReady) {
        break
    }
    Start-Sleep -Milliseconds 400
}

# 5. Open platform in default browser
Start-Process 'http://127.0.0.1:5173'
