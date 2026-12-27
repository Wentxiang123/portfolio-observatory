param([switch]$NoDialog)
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$logDir = Join-Path $root 'var\logs'
if (!(Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$launcherErrLog = Join-Path $logDir 'launcher-error.log'
$launcherUpgradeLog = Join-Path $logDir 'launcher-upgrade.log'

function Write-UpgradeLog([string]$Message) {
    $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    try {
        Add-Content -LiteralPath $launcherUpgradeLog -Value "[$stamp] $Message" -Encoding UTF8
    } catch {}
}

function Show-LauncherError([string]$Message) {
    $stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
    $entry = "[$stamp] $Message"
    try {
        Add-Content -LiteralPath $launcherErrLog -Value $entry -Encoding UTF8
    } catch {}
    if (!$NoDialog -and [Environment]::UserInteractive) {
        try {
            Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
            $dialogMsg = $Message + [Environment]::NewLine + [Environment]::NewLine + 'Log: ' + $launcherErrLog
            [void][System.Windows.Forms.MessageBox]::Show(
                $dialogMsg,
                'Portfolio Observatory',
                [System.Windows.Forms.MessageBoxButtons]::OK,
                [System.Windows.Forms.MessageBoxIcon]::Error
            )
        } catch {}
    }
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

function Invoke-ProcessCaptured([string]$FilePath, [string[]]$ArgumentList, [string]$WorkingDir, [hashtable]$ExtraEnv) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $psi.WorkingDirectory = $WorkingDir
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $psi.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    $escapedArgs = foreach ($a in $ArgumentList) {
        if ($a -match '[\s"]') { '"' + ($a -replace '"', '\"') + '"' } else { $a }
    }
    $psi.Arguments = ($escapedArgs -join ' ')
    if ($ExtraEnv) {
        foreach ($k in $ExtraEnv.Keys) {
            $psi.EnvironmentVariables[$k] = [string]$ExtraEnv[$k]
        }
    }
    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    [void]$proc.Start()
    $outTask = $proc.StandardOutput.ReadToEndAsync()
    $errTask = $proc.StandardError.ReadToEndAsync()
    $proc.WaitForExit()
    return [PSCustomObject]@{
        ExitCode = $proc.ExitCode
        StdOut   = $outTask.Result.Trim()
        StdErr   = $errTask.Result.Trim()
    }
}

function Stop-ProjectApiOnPort8000([string]$ProjectRoot) {
    if (!(Test-LocalPort 8000)) { return }
    $procs = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" -ErrorAction SilentlyContinue
    $stoppedAny = $false
    foreach ($p in $procs) {
        $cmd = [string]$p.CommandLine
        if ($cmd -match 'uvicorn' -and $cmd -match 'app\.main:app' -and $cmd -match '8000') {
            if ($cmd.IndexOf($ProjectRoot, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 -or $cmd -match 'services\\api') {
                try {
                    Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
                    $stoppedAny = $true
                } catch {}
            }
        }
    }
    if ($stoppedAny) {
        $waitUntil = (Get-Date).AddSeconds(6)
        while ((Get-Date) -lt $waitUntil) {
            if (!(Test-LocalPort 8000)) { break }
            Start-Sleep -Milliseconds 250
        }
    }
}

function Invoke-InteractiveSchemaUpgrade([string]$DbVer, [string]$HeadVer, [string]$ProjectRoot) {
    if ($DbVer -eq 'none' -or $DbVer -match ',') {
        throw "当前日常库迁移状态异常 (db=$DbVer, repo_head=$HeadVer)，请人工核查后再升级。"
    }
    if ($DbVer -match '^\d+$' -and $HeadVer -match '^\d+$' -and [int]$DbVer -gt [int]$HeadVer) {
        throw "日常库版本 ($DbVer) 高于当前代码版本 ($HeadVer)，禁止自动降级，请核对代码分支。"
    }

    Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
    $promptLines = @(
        "检测到代码更新了数据库结构：",
        "  当前日常库版本：$DbVer",
        "  代码目标版本：$HeadVer",
        "",
        "点击【是(Y)】将自动按安全流程升级并打开网页：",
        "  1. 对日常库执行完整备份与校验（保存至 var\private\backups）",
        "  2. 校验通过后执行安全增量升级（仅新增表/字段，不删改已有数据）",
        "  3. 重启旧后端进程并自动打开页面",
        "",
        "点击【否(N)】取消本次启动，不会修改数据库。"
    )
    $choice = [System.Windows.Forms.MessageBox]::Show(
        ($promptLines -join [Environment]::NewLine),
        '持仓观测站 - 数据库安全升级',
        [System.Windows.Forms.MessageBoxButtons]::YesNo,
        [System.Windows.Forms.MessageBoxIcon]::Question
    )
    if ($choice -ne [System.Windows.Forms.DialogResult]::Yes) {
        Write-UpgradeLog "User cancelled interactive upgrade ($DbVer -> $HeadVer)."
        return $false
    }

    $pyExe = Join-Path $ProjectRoot 'services\api\.venv\Scripts\python.exe'
    $apiDir = Join-Path $ProjectRoot 'services\api'
    $backupScript = Join-Path $ProjectRoot 'scripts\backup_restore.py'
    $pyEnv = @{
        'PYTHONPATH'       = $apiDir
        'PYTHONUTF8'       = '1'
        'PYTHONIOENCODING' = 'utf-8'
    }

    Write-UpgradeLog "Starting interactive upgrade ($DbVer -> $HeadVer): step 1 backup."
    $backupRes = Invoke-ProcessCaptured -FilePath $pyExe -ArgumentList @($backupScript, 'backup') -WorkingDir $ProjectRoot -ExtraEnv $pyEnv
    if ($backupRes.ExitCode -ne 0) {
        $detail = if ($backupRes.StdErr) { $backupRes.StdErr } else { $backupRes.StdOut }
        throw "升级前自动备份失败，已中止升级（未修改日常库）：$detail"
    }
    try {
        $backupJson = $backupRes.StdOut | ConvertFrom-Json
    } catch {
        throw "升级前备份结果解析失败，已中止升级（未修改日常库）。"
    }
    if (!$backupJson.ok -or ![string]$backupJson.backup_dir) {
        throw "升级前自动备份未返回有效目录，已中止升级（未修改日常库）。"
    }
    $backupDir = [string]$backupJson.backup_dir
    Write-UpgradeLog "Backup created: $backupDir"

    $verifyRes = Invoke-ProcessCaptured -FilePath $pyExe -ArgumentList @($backupScript, 'verify', '--backup-dir', $backupDir) -WorkingDir $ProjectRoot -ExtraEnv $pyEnv
    if ($verifyRes.ExitCode -ne 0) {
        $detail = if ($verifyRes.StdErr) { $verifyRes.StdErr } else { $verifyRes.StdOut }
        throw "备份完整性校验失败，已中止升级（未修改日常库）：$detail"
    }
    try {
        $verifyJson = $verifyRes.StdOut | ConvertFrom-Json
    } catch {
        throw "备份校验结果解析失败，已中止升级（未修改日常库）。"
    }
    if (!$verifyJson.ok) {
        throw "备份完整性校验未通过，已中止升级（未修改日常库）。"
    }
    Write-UpgradeLog "Backup verified OK: $backupDir"

    # Run explicit incremental upgrade after verified backup
    & (Join-Path $ProjectRoot 'scripts\setup.ps1') | Out-Null
    & (Join-Path $ProjectRoot 'scripts\setup.ps1') -StartOnly
    Write-UpgradeLog "Upgrade succeeded ($DbVer -> $HeadVer). Restarting stale API if running."
    Stop-ProjectApiOnPort8000 -ProjectRoot $ProjectRoot
    return $true
}

$mutex = New-Object System.Threading.Mutex($false, 'Local\PortfolioObservatoryLauncherMutex')
$hasLock = $false
try {
    try {
        $hasLock = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
        $hasLock = $true
    }
    if (!$hasLock) {
        # Another launcher instance is already starting services; exit cleanly to avoid race.
        exit 0
    }

    # 1. Start and verify the existing project cluster without migrations or seed writes.
    $setupScript = Join-Path $root 'scripts\setup.ps1'
    try {
        & $setupScript -StartOnly
    } catch {
        $checkErr = $_.Exception.Message
        if (!$NoDialog -and [Environment]::UserInteractive -and $checkErr -match 'Schema mismatch \(db=(?<db>[^,\s\)]+),\s*repo_head=(?<head>[^\s\)]+)\)') {
            $upgraded = Invoke-InteractiveSchemaUpgrade -DbVer $Matches['db'] -HeadVer $Matches['head'] -ProjectRoot $root
            if (!$upgraded) {
                exit 0
            }
        } else {
            throw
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
            -ArgumentList '-m', 'uvicorn', 'app.main:app', '--app-dir', $apiDir, '--host', '127.0.0.1', '--port', '8000', '--no-access-log' `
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
    $apiReady = $false
    $webReady = $false
    while ((Get-Date) -lt $deadline) {
        $apiReady = Test-LocalPort 8000
        $webReady = Test-LocalPort 5173
        if ($apiReady -and $webReady) {
            break
        }
        Start-Sleep -Milliseconds 400
    }

    if (!$apiReady -or !$webReady) { throw "Platform startup timed out (apiReady=$apiReady, webReady=$webReady)." }
    $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 5
    if ($health.status -ne 'ok' -or $health.mode -ne 'local-single-user' -or $health.version -ne (Get-Content (Join-Path $root 'VERSION') -Raw).Trim()) {
        throw 'Unexpected API on port 8000.'
    }
    $web = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:5173/' -TimeoutSec 5
    if ($web.Content -notmatch 'src="/src/main\.tsx(\?[^"]*)?"') { throw 'Unexpected web app on port 5173.' }
    # 5. Open platform in default browser
    Start-Process 'http://127.0.0.1:5173'
} catch {
    $errMsg = $_.Exception.Message
    if ($hasLock) {
        try { $mutex.ReleaseMutex() } catch {}
        $hasLock = $false
    }
    Show-LauncherError $errMsg
    exit 1
} finally {
    if ($hasLock) {
        try { $mutex.ReleaseMutex() } catch {}
    }
    $mutex.Dispose()
}
