param(
    [switch]$NoDialog,
    [switch]$FunctionsOnly
)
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

function Get-ExpectedWebTitle([string]$ProjectRoot) {
    $indexPath = Join-Path $ProjectRoot 'apps\web\index.html'
    if (Test-Path -LiteralPath $indexPath) {
        try {
            $html = [System.IO.File]::ReadAllText($indexPath, [System.Text.Encoding]::UTF8)
            if ($html -match '<title>\s*([^<]+?)\s*</title>') {
                return $Matches[1].Trim()
            }
        } catch {}
    }
    return ([string]::new([char[]]@(0x6301, 0x4ED3, 0x89C2, 0x6D4B, 0x7AD9)))
}

function Invoke-LocalHttpGet([string]$Url, [int]$TimeoutMs = 5000) {
    $resp = $null
    $reader = $null
    try {
        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Method = 'GET'
        $req.AllowAutoRedirect = $false
        $req.Proxy = [System.Net.GlobalProxySelection]::GetEmptyWebProxy()
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $req.KeepAlive = $false
        $resp = [System.Net.HttpWebResponse]$req.GetResponse()
        $statusCode = [int]$resp.StatusCode
        $stream = $resp.GetResponseStream()
        $reader = New-Object System.IO.StreamReader($stream, [System.Text.Encoding]::UTF8)
        $body = $reader.ReadToEnd()
        if ($statusCode -ne 200) {
            return [PSCustomObject]@{
                Ok         = $false
                StatusCode = $statusCode
                Content    = $body
                Error      = "Unexpected HTTP status $statusCode (redirects/non-200 rejected)."
            }
        }
        return [PSCustomObject]@{
            Ok         = $true
            StatusCode = $statusCode
            Content    = $body
            Error      = ''
        }
    } catch [System.Net.WebException] {
        $code = 0
        if ($_.Exception.Response -ne $null) {
            try { $code = [int]$_.Exception.Response.StatusCode } catch {}
            try { $_.Exception.Response.Close() } catch {}
        }
        return [PSCustomObject]@{
            Ok         = $false
            StatusCode = $code
            Content    = ''
            Error      = $_.Exception.Message
        }
    } catch {
        return [PSCustomObject]@{
            Ok         = $false
            StatusCode = 0
            Content    = ''
            Error      = $_.Exception.Message
        }
    } finally {
        if ($reader -ne $null) { try { $reader.Dispose() } catch {} }
        if ($resp -ne $null) { try { $resp.Close() } catch {} }
    }
}

function Test-ApiHealth([int]$Port, [string]$ExpectedVersion, [int]$TimeoutMs = 5000) {
    $res = Invoke-LocalHttpGet -Url "http://127.0.0.1:$Port/api/health" -TimeoutMs $TimeoutMs
    if (!$res.Ok) {
        $wrong = ($res.StatusCode -in @(301, 302, 303, 307, 308, 400, 401, 403, 404, 405))
        return [PSCustomObject]@{
            Ok           = $false
            WrongService = $wrong
            Error        = if ($res.StatusCode -gt 0) { "HTTP $($res.StatusCode): $($res.Error)" } else { $res.Error }
        }
    }
    try {
        $health = $res.Content | ConvertFrom-Json
        if (
            $health.status -eq 'ok' -and
            $health.mode -eq 'local-single-user' -and
            $health.version -eq $ExpectedVersion
        ) {
            return [PSCustomObject]@{ Ok = $true; WrongService = $false; Error = '' }
        }
        return [PSCustomObject]@{
            Ok           = $false
            WrongService = $true
            Error        = "Unexpected API on port $Port (status=$($health.status), mode=$($health.mode), version=$($health.version))."
        }
    } catch {
        return [PSCustomObject]@{
            Ok           = $false
            WrongService = $true
            Error        = "Unexpected non-JSON response on port ${Port}: $($_.Exception.Message)"
        }
    }
}

function Test-WebHealth([int]$Port, [string]$ExpectedTitle = '', [int]$TimeoutMs = 5000) {
    $res = Invoke-LocalHttpGet -Url "http://127.0.0.1:$Port/" -TimeoutMs $TimeoutMs
    if (!$res.Ok) {
        $wrong = ($res.StatusCode -in @(301, 302, 303, 307, 308, 400, 401, 403, 404, 405))
        return [PSCustomObject]@{
            Ok           = $false
            WrongService = $wrong
            Error        = if ($res.StatusCode -gt 0) { "HTTP $($res.StatusCode): $($res.Error)" } else { $res.Error }
        }
    }
    $hasMainEntry = ($res.Content -match 'src="/src/main\.tsx(\?[^"]*)?"')
    $titleNeedle = if ([string]::IsNullOrWhiteSpace($ExpectedTitle)) {
        [string]::new([char[]]@(0x6301, 0x4ED3, 0x89C2, 0x6D4B, 0x7AD9))
    } else {
        $ExpectedTitle.Trim()
    }
    $hasTitle = ($res.Content.IndexOf($titleNeedle, [System.StringComparison]::Ordinal) -ge 0)
    if ($hasMainEntry -and $hasTitle) {
        return [PSCustomObject]@{ Ok = $true; WrongService = $false; Error = '' }
    }
    return [PSCustomObject]@{
        Ok           = $false
        WrongService = $true
        Error        = "Unexpected web app on port $Port (missing project entry or title)."
    }
}

function Wait-PlatformReady {
    param(
        [int]$ApiPort = 8000,
        [int]$WebPort = 5173,
        [string]$ExpectedVersion,
        [string]$ExpectedWebTitle = '',
        [int]$TimeoutSec = 45,
        [int]$PollIntervalMs = 500,
        [int]$HttpTimeoutMs = 5000,
        [bool]$ApiPreExisting = $false,
        [bool]$WebPreExisting = $false,
        $ApiProcess = $null,
        $WebProcess = $null
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $apiReady = $false
    $webReady = $false
    $apiWrongHits = 0
    $webWrongHits = 0
    $lastApiErr = "Port $ApiPort not listening yet."
    $lastWebErr = "Port $WebPort not listening yet."

    while ((Get-Date) -lt $deadline) {
        if ($ApiProcess -ne $null -and $ApiProcess.HasExited) {
            throw "Backend API process exited prematurely (exit_code=$($ApiProcess.ExitCode))."
        }
        if ($WebProcess -ne $null -and $WebProcess.HasExited) {
            throw "Frontend Web process exited prematurely (exit_code=$($WebProcess.ExitCode))."
        }

        if (!$apiReady) {
            if (Test-LocalPort $ApiPort) {
                $chk = Test-ApiHealth -Port $ApiPort -ExpectedVersion $ExpectedVersion -TimeoutMs $HttpTimeoutMs
                if ($chk.Ok) {
                    $apiReady = $true
                    $lastApiErr = ''
                } else {
                    $lastApiErr = $chk.Error
                    if ($chk.WrongService -and $ApiPreExisting) {
                        $apiWrongHits += 1
                        if ($apiWrongHits -ge 2) {
                            throw "Wrong service already listening on API port ${ApiPort}: $lastApiErr"
                        }
                    } else {
                        $apiWrongHits = 0
                    }
                }
            }
        }
        if (!$webReady) {
            if (Test-LocalPort $WebPort) {
                $chk = Test-WebHealth -Port $WebPort -ExpectedTitle $ExpectedWebTitle -TimeoutMs $HttpTimeoutMs
                if ($chk.Ok) {
                    $webReady = $true
                    $lastWebErr = ''
                } else {
                    $lastWebErr = $chk.Error
                    if ($chk.WrongService -and $WebPreExisting) {
                        $webWrongHits += 1
                        if ($webWrongHits -ge 2) {
                            throw "Wrong service already listening on Web port ${WebPort}: $lastWebErr"
                        }
                    } else {
                        $webWrongHits = 0
                    }
                }
            }
        }

        if ($apiReady -and $webReady) {
            # Final simultaneous verification so a side that died while the other booted is NEVER treated as ready!
            $finalApi = Test-ApiHealth -Port $ApiPort -ExpectedVersion $ExpectedVersion -TimeoutMs $HttpTimeoutMs
            $finalWeb = Test-WebHealth -Port $WebPort -ExpectedTitle $ExpectedWebTitle -TimeoutMs $HttpTimeoutMs
            if ($finalApi.Ok -and $finalWeb.Ok) {
                return [PSCustomObject]@{ ApiReady = $true; WebReady = $true }
            }
            if (!$finalApi.Ok) {
                $apiReady = $false
                $lastApiErr = $finalApi.Error
            }
            if (!$finalWeb.Ok) {
                $webReady = $false
                $lastWebErr = $finalWeb.Error
            }
        }
        Start-Sleep -Milliseconds $PollIntervalMs
    }

    $details = @()
    if (!$apiReady) { $details += "API($ApiPort): $lastApiErr" }
    if (!$webReady) { $details += "Web($WebPort): $lastWebErr" }
    throw "Platform startup timed out (apiReady=$apiReady, webReady=$webReady). $($details -join '; ')"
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

if ($FunctionsOnly) {
    return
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
    $apiPreExisting = Test-LocalPort 8000
    $apiProc = $null
    if (!$apiPreExisting) {
        $pyExe = Join-Path $root 'services\api\.venv\Scripts\python.exe'
        $apiDir = Join-Path $root 'services\api'
        $apiLogOut = Join-Path $logDir 'api-launcher.out.log'
        $apiLogErr = Join-Path $logDir 'api-launcher.err.log'
        $env:PYTHONPATH = $apiDir
        $apiProc = Start-Process -FilePath $pyExe `
            -ArgumentList '-m', 'uvicorn', 'app.main:app', '--app-dir', $apiDir, '--host', '127.0.0.1', '--port', '8000', '--no-access-log' `
            -WorkingDirectory $root `
            -WindowStyle Hidden `
            -PassThru `
            -RedirectStandardOutput $apiLogOut `
            -RedirectStandardError $apiLogErr
    }

    # 3. Start Frontend Web (127.0.0.1:5173) if not already listening
    $webPreExisting = Test-LocalPort 5173
    $webProc = $null
    if (!$webPreExisting) {
        $webDir = Join-Path $root 'apps\web'
        $webLogOut = Join-Path $logDir 'web-launcher.out.log'
        $webLogErr = Join-Path $logDir 'web-launcher.err.log'
        $webProc = Start-Process -FilePath 'cmd.exe' `
            -ArgumentList '/c', 'npm.cmd run dev -- --host 127.0.0.1 --port 5173' `
            -WorkingDirectory $webDir `
            -WindowStyle Hidden `
            -PassThru `
            -RedirectStandardOutput $webLogOut `
            -RedirectStandardError $webLogErr
    }

    # 4. Wait for backend & frontend HTTP health checks with retries (up to 45s, bypassing system proxy)
    $expectedVersion = (Get-Content (Join-Path $root 'VERSION') -Raw).Trim()
    $expectedWebTitle = Get-ExpectedWebTitle -ProjectRoot $root
    [void](Wait-PlatformReady `
        -ApiPort 8000 `
        -WebPort 5173 `
        -ExpectedVersion $expectedVersion `
        -ExpectedWebTitle $expectedWebTitle `
        -TimeoutSec 45 `
        -ApiPreExisting $apiPreExisting `
        -WebPreExisting $webPreExisting `
        -ApiProcess $apiProc `
        -WebProcess $webProc)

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
