# Novel Factory 一键启动脚本（Windows / PowerShell）
# 功能：检查 MongoDB -> 启动后端(8010) -> 等待健康检查 -> 启动前端(5173) -> 输出访问地址
# 日志：data\logs\backend.out.log / backend.err.log / frontend.out.log / frontend.err.log
$ErrorActionPreference = "Stop"
$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8

$Root = Split-Path -Parent $PSScriptRoot
$Data = Join-Path $Root "data"
$Logs = Join-Path $Data "logs"
New-Item -ItemType Directory -Force -Path $Logs | Out-Null

$BackendPort = if ($env:NF_API_PORT) { [int]$env:NF_API_PORT } else { 8010 }
$BackendHost = if ($env:NF_API_HOST) { $env:NF_API_HOST } else { "0.0.0.0" }
$FrontendPort = if ($env:NF_FRONTEND_PORT) { [int]$env:NF_FRONTEND_PORT } else { 5173 }
$BackendPidFile = Join-Path $Data "backend.pid"
$FrontendPidFile = Join-Path $Data "frontend.pid"

# 局域网访问地址：优先取默认路由网卡的内网 IPv4，其次取全部非回环 IPv4
$LanIps = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
    Select-Object -ExpandProperty IPAddress -Unique)
$PrimaryIp = $null
try {
    $defaultRoute = Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue |
        Sort-Object RouteMetric, InterfaceMetric | Select-Object -First 1
    if ($defaultRoute) {
        $PrimaryIp = Get-NetIPAddress -InterfaceIndex $defaultRoute.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue |
            Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } |
            Select-Object -First 1 -ExpandProperty IPAddress
    }
} catch {}
if (-not $PrimaryIp -and $LanIps.Count -gt 0) { $PrimaryIp = $LanIps[0] }
if (-not $PrimaryIp) { $PrimaryIp = "127.0.0.1" }

function Resolve-Python {
    if ($env:NF_PYTHON -and (Test-Path $env:NF_PYTHON)) { return $env:NF_PYTHON }
    $candidates = @(
        "C:\Users\29342\AppData\Local\Programs\Python\Python312\python.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe")
    )
    foreach ($c in $candidates) { if ($c -and (Test-Path $c)) { return $c } }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    throw "未找到 Python 3.12 解释器，请设置环境变量 NF_PYTHON 指向 python.exe"
}

function Test-Http([string]$Url, [int]$TimeoutSec = 2) {
    try {
        $headers = @{ "X-NovelFactory-Client" = "start-script" }
        if ($env:NF_API_TOKEN) { $headers["X-API-Token"] = $env:NF_API_TOKEN }
        $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec -Headers $headers -ErrorAction Stop
        return $r.StatusCode -ge 200 -and $r.StatusCode -lt 500
    } catch { return $false }
}

function Test-Health([string]$Url, [int]$TimeoutSec = 2) {
    # 后端健康必须 HTTP 200 且 JSON data.status == "ok"（401/404/degraded 都不算就绪）
    try {
        $headers = @{ "X-NovelFactory-Client" = "start-script" }
        if ($env:NF_API_TOKEN) { $headers["X-API-Token"] = $env:NF_API_TOKEN }
        $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec -Headers $headers -ErrorAction Stop
        if ($r.StatusCode -ne 200) { return $false }
        $json = $r.Content | ConvertFrom-Json
        return $json.data.status -eq "ok"
    } catch { return $false }
}

function Save-PidFile([string]$PidFile, $Proc) {
    # 记录 PID + 进程名 + 启动时间，停止时校验身份防 PID 复用误杀
    $startTicks = ""
    try { $startTicks = $Proc.StartTime.Ticks } catch {}
    Set-Content -Path $PidFile -Value "$($Proc.Id)|$($Proc.ProcessName)|$startTicks" -Encoding ascii
}

function Test-PidIdentity([string]$PidFile) {
    if (-not (Test-Path $PidFile)) { return $null }
    $line = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $line) { return $null }
    $parts = $line -split "\|"
    $proc = Get-Process -Id ([int]$parts[0]) -ErrorAction SilentlyContinue
    if (-not $proc) { return $null }
    if ($parts.Count -ge 2 -and $parts[1] -and $proc.ProcessName -ne $parts[1]) {
        Write-Host "[警告] PID $($parts[0]) 已被其他进程复用（$($proc.ProcessName)），不终止" -ForegroundColor Yellow
        return $null
    }
    if ($parts.Count -ge 3 -and $parts[2]) {
        try {
            if ($proc.StartTime.Ticks -ne [int64]$parts[2]) {
                Write-Host "[警告] PID $($parts[0]) 启动时间不匹配（疑似复用），不终止" -ForegroundColor Yellow
                return $null
            }
        } catch {}
    }
    return $proc
}

function Test-PidAlive([string]$PidFile) {
    return [bool](Test-PidIdentity $PidFile)
}

function Stop-ByPidFile([string]$PidFile) {
    if (-not (Test-Path $PidFile)) { return }
    $proc = Test-PidIdentity $PidFile
    if ($proc) {
        try { & taskkill.exe /PID $proc.Id /T /F *> $null } catch {}
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}


function Get-NewestWriteTime([string]$Dir, [string[]]$Exts) {
    if (-not (Test-Path $Dir)) { return $null }
    $f = Get-ChildItem -Path $Dir -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { $Exts -contains $_.Extension.ToLower() -and $_.FullName -notmatch '\\(__pycache__|node_modules|dist)\\' } |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($f) { return $f.LastWriteTime }
    return $null
}

function Invoke-FrontendBuildIfStale([string]$FrontendDir, [string]$Logs) {
    # dist 缺失或源码比 dist 新就自动重建，8010 直出界面不再是旧版
    $distIndex = Join-Path $FrontendDir "dist\index.html"
    $newestSrc = Get-NewestWriteTime (Join-Path $FrontendDir "src") @(".vue", ".ts", ".js", ".css")
    $stale = (-not (Test-Path $distIndex)) -or ($newestSrc -and $newestSrc -gt (Get-Item $distIndex).LastWriteTime)
    if (-not $stale) { return }
    Write-Host "[3/3] 前端 dist 缺失或已过期，自动重新构建..." -ForegroundColor Cyan
    Push-Location $FrontendDir
    & cmd.exe /c "npm run build" *> (Join-Path $Logs "npm-build.log")
    $buildCode = $LASTEXITCODE
    Pop-Location
    if ($buildCode -ne 0) { Write-Host "[警告] 前端构建失败，详见 $(Join-Path $Logs 'npm-build.log')；8010 直出界面可能仍是旧版" -ForegroundColor Yellow }
    else { Write-Host "[3/3] 前端 dist 已更新" -ForegroundColor Green }
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " Novel Factory · AI 小说生产工厂  一键启动" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# ---------- 1. MongoDB ----------
# 解析 NF_MONGODB_URI：远程/云端地址不探测本机、不尝试启动本机服务，
# 以后端健康检查为准；本机地址按 URI 中的主机/端口探测。
$MongoHost = "127.0.0.1"; $MongoPort = 27017; $MongoRemote = $false
if ($env:NF_MONGODB_URI) {
    if ($env:NF_MONGODB_URI -match "^mongodb\+srv://") {
        $MongoRemote = $true
    } elseif ($env:NF_MONGODB_URI -match "^mongodb://(?:[^@/]+@)?([^/:,?]+)(?::(\d+))?") {
        $MongoHost = $Matches[1]
        if ($Matches[2]) { $MongoPort = [int]$Matches[2] }
        if ($MongoHost -notin @("127.0.0.1", "localhost", "::1")) { $MongoRemote = $true }
    } else {
        $MongoRemote = $true
        Write-Host "[1/3] NF_MONGODB_URI 无法解析主机，跳过本机探测，以后端健康检查为准" -ForegroundColor Yellow
    }
}
if ($MongoRemote) {
    Write-Host "[1/3] MongoDB 为远程地址（NF_MONGODB_URI），跳过本机探测/服务启动，以后端健康检查为准" -ForegroundColor Yellow
} else {
    $mongoOk = $false
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $mongoOk = $tcp.ConnectAsync($MongoHost, $MongoPort).Wait(1500) -and $tcp.Connected
        $tcp.Close()
    } catch { $mongoOk = $false }
    if (-not $mongoOk) {
        Write-Host "[1/3] MongoDB 未监听 ${MongoHost}:$MongoPort，尝试启动 Windows 服务 MongoDB ..." -ForegroundColor Yellow
        try { Start-Service -Name "MongoDB" -ErrorAction Stop } catch { Write-Host "       无法自动启动服务：$($_.Exception.Message)" -ForegroundColor Yellow }
        Start-Sleep -Seconds 3
        try {
            $tcp = New-Object System.Net.Sockets.TcpClient
            $mongoOk = $tcp.ConnectAsync($MongoHost, $MongoPort).Wait(1500) -and $tcp.Connected
            $tcp.Close()
        } catch { $mongoOk = $false }
    }
    if (-not $mongoOk) {
        Write-Host "[错误] MongoDB 不可用，请先启动本机 MongoDB 服务（服务名 MongoDB）后重试。" -ForegroundColor Red
        exit 1
    }
    Write-Host "[1/3] MongoDB 连接正常 (${MongoHost}:$MongoPort)" -ForegroundColor Green
}

# ---------- 2. 后端 ----------
$Python = Resolve-Python
$HealthUrl = "http://127.0.0.1:$BackendPort/api/health"
$backendStale = $false
if (Test-Health $HealthUrl 2) {
    # git pull 后旧进程不会自动加载新代码：源码比进程启动时间新就重启
    # 只停 pid 文件里本脚本自己启动的进程（Test-PidIdentity 校验 PID 复用）
    $runningBackend = Test-PidIdentity $BackendPidFile
    $newestBackendSrc = Get-NewestWriteTime (Join-Path $Root "backend\app") @(".py")
    if ($runningBackend -and $newestBackendSrc -and $newestBackendSrc -gt $runningBackend.StartTime) {
        Write-Host "[2/3] 后端源码已更新（git pull 后），重启后端加载新代码..." -ForegroundColor Yellow
        Stop-ByPidFile $BackendPidFile
        Start-Sleep -Milliseconds 800
        $backendStale = $true
    } elseif (-not $runningBackend -and $newestBackendSrc) {
        # 不是本脚本启动的：查监听进程启动时间，确实旧于源码才警告，绝不代杀
        try {
            $listenPid = (Get-NetTCPConnection -LocalPort $BackendPort -State Listen -ErrorAction Stop |
                Select-Object -First 1).OwningProcess
            $listenProc = Get-Process -Id $listenPid -ErrorAction Stop
            if ($newestBackendSrc -gt $listenProc.StartTime) {
                Write-Host "[警告] 后端已在运行但不是本脚本启动的，且源码比它新；请先停掉旧后端再启动，否则跑的还是旧代码" -ForegroundColor Yellow
            }
        } catch {}
    }
}
if ((Test-Health $HealthUrl 2) -and -not $backendStale) {
    Write-Host "[2/3] 后端已在运行：http://${PrimaryIp}:$BackendPort（监听 $BackendHost）" -ForegroundColor Green
} else {
    Stop-ByPidFile $BackendPidFile
    $outLog = Join-Path $Logs "backend.out.log"
    $errLog = Join-Path $Logs "backend.err.log"
    Write-Host "[2/3] 启动后端（uvicorn ${BackendHost}:$BackendPort）..." -ForegroundColor Cyan
    $env:NF_API_PORT = "$BackendPort"
    $env:NF_FRONTEND_PORT = "$FrontendPort"
    if (-not $env:NF_CORS_ORIGINS) {
        # 允许本机与局域网 IP 通过前端开发服务(5173)或后端直出(8010)访问
        $corsHosts = @("127.0.0.1", "localhost", "0.0.0.0") + $LanIps | Select-Object -Unique
        $corsOrigins = @()
        foreach ($h in $corsHosts) {
            $corsOrigins += "http://${h}:$FrontendPort"
            $corsOrigins += "http://${h}:$BackendPort"
        }
        $env:NF_CORS_ORIGINS = ($corsOrigins -join ",")
    }
    $backend = Start-Process -FilePath $Python `
        -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "$BackendHost", "--port", "$BackendPort", "--log-level", "info") `
        -WorkingDirectory (Join-Path $Root "backend") `
        -RedirectStandardOutput $outLog -RedirectStandardError $errLog `
        -WindowStyle Hidden -PassThru
    Save-PidFile $BackendPidFile $backend
    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 750
        if (Test-Health $HealthUrl 2) { $ready = $true; break }
        if ($backend.HasExited) { break }
    }
    if (-not $ready) {
        Write-Host "[错误] 后端健康检查失败（$HealthUrl）。请查看日志：$errLog" -ForegroundColor Red
        if (Test-Path $errLog) { Get-Content $errLog -Tail 30 | ForEach-Object { Write-Host "   $_" -ForegroundColor DarkYellow } }
        Stop-ByPidFile $BackendPidFile
        exit 1
    }
    Write-Host "[2/3] 后端健康检查通过：$HealthUrl （PID $($backend.Id)）" -ForegroundColor Green
}

# ---------- 3. 前端 ----------
$FrontendDir = Join-Path $Root "frontend"
$DevUrl = "http://127.0.0.1:$FrontendPort/"
if (-not (Test-Path (Join-Path $FrontendDir "package.json"))) {
    Write-Host "[3/3] 未找到 frontend/package.json，跳过前端启动（后端已在 http://${PrimaryIp}:$BackendPort 提供 API）" -ForegroundColor Yellow
} elseif (Test-Http $DevUrl 2) {
    Write-Host "[3/3] 前端开发服务已在运行：http://${PrimaryIp}:$FrontendPort/（5173 热更新新源码；8010 直出需 dist 最新）" -ForegroundColor Green
    Invoke-FrontendBuildIfStale $FrontendDir $Logs
} else {
    if (-not (Test-Path (Join-Path $FrontendDir "node_modules"))) {
        Write-Host "[3/3] 首次启动：安装前端依赖（npm install，可能需要几分钟）..." -ForegroundColor Cyan
        Push-Location $FrontendDir
        & cmd.exe /c "npm install --no-audit --no-fund" *> (Join-Path $Logs "npm-install.log")
        $installCode = $LASTEXITCODE
        Pop-Location
        if ($installCode -ne 0) {
            Write-Host "[错误] npm install 失败，详见 $(Join-Path $Logs 'npm-install.log')" -ForegroundColor Red
            exit 1
        }
    }
    Invoke-FrontendBuildIfStale $FrontendDir $Logs
    Stop-ByPidFile $FrontendPidFile
    $fOut = Join-Path $Logs "frontend.out.log"
    $fErr = Join-Path $Logs "frontend.err.log"
    Write-Host "[3/3] 启动前端开发服务（http://${PrimaryIp}:$FrontendPort，/api 代理到 $BackendPort）..." -ForegroundColor Cyan
    $frontend = Start-Process -FilePath "cmd.exe" `
        -ArgumentList @("/c", "npm run dev -- --host 0.0.0.0 --port $FrontendPort --strictPort") `
        -WorkingDirectory $FrontendDir `
        -RedirectStandardOutput $fOut -RedirectStandardError $fErr `
        -WindowStyle Hidden -PassThru
    Save-PidFile $FrontendPidFile $frontend
    $fready = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 750
        if (Test-Http $DevUrl 2) { $fready = $true; break }
        if ($frontend.HasExited) { break }
    }
    if ($fready) {
        Write-Host "[3/3] 前端已就绪：$DevUrl （PID $($frontend.Id)）" -ForegroundColor Green
    } else {
        Write-Host "[警告] 前端开发服务尚未就绪，请查看日志：$fErr" -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "------------------------------------------------------------" -ForegroundColor Cyan
Write-Host " 前端界面（开发服务）： http://${PrimaryIp}:$FrontendPort/" -ForegroundColor White
Write-Host " 后端 API 文档：        http://${PrimaryIp}:$BackendPort/docs" -ForegroundColor White
Write-Host " 健康检查：             http://${PrimaryIp}:$BackendPort/api/health" -ForegroundColor White
Write-Host " 日志目录：             $Logs" -ForegroundColor White
Write-Host " 停止服务：             scripts\stop.bat  （或 scripts\stop.ps1）" -ForegroundColor White
Write-Host "------------------------------------------------------------" -ForegroundColor Cyan
Write-Host "提示：前端构建产物存在时，后端 http://${PrimaryIp}:$BackendPort 也可直接访问界面；服务监听 0.0.0.0，可用局域网 IP 访问。" -ForegroundColor DarkGray
