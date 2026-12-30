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
$BackendHost = if ($env:NF_API_HOST) { $env:NF_API_HOST } else { "127.0.0.1" }
$FrontendPort = if ($env:NF_FRONTEND_PORT) { [int]$env:NF_FRONTEND_PORT } else { 5173 }
$BackendPidFile = Join-Path $Data "backend.pid"
$FrontendPidFile = Join-Path $Data "frontend.pid"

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

function Test-PidAlive([string]$PidFile) {
    if (-not (Test-Path $PidFile)) { return $false }
    $procId = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if (-not $procId) { return $false }
    return [bool](Get-Process -Id ([int]$procId) -ErrorAction SilentlyContinue)
}

function Stop-ByPidFile([string]$PidFile) {
    if (-not (Test-Path $PidFile)) { return }
    $procId = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($procId) {
        try { & taskkill.exe /PID ([int]$procId) /T /F *> $null } catch {}
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " Novel Factory · AI 小说生产工厂  一键启动" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# ---------- 1. MongoDB ----------
$mongoOk = $false
try {
    $tcp = New-Object System.Net.Sockets.TcpClient
    $mongoOk = $tcp.ConnectAsync("127.0.0.1", 27017).Wait(1500) -and $tcp.Connected
    $tcp.Close()
} catch { $mongoOk = $false }
if (-not $mongoOk) {
    Write-Host "[1/3] MongoDB 未监听 127.0.0.1:27017，尝试启动 Windows 服务 MongoDB ..." -ForegroundColor Yellow
    try { Start-Service -Name "MongoDB" -ErrorAction Stop } catch { Write-Host "       无法自动启动服务：$($_.Exception.Message)" -ForegroundColor Yellow }
    Start-Sleep -Seconds 3
    try {
        $tcp = New-Object System.Net.Sockets.TcpClient
        $mongoOk = $tcp.ConnectAsync("127.0.0.1", 27017).Wait(1500) -and $tcp.Connected
        $tcp.Close()
    } catch { $mongoOk = $false }
}
if (-not $mongoOk) {
    Write-Host "[错误] MongoDB 不可用，请先启动本机 MongoDB 服务（服务名 MongoDB）后重试。" -ForegroundColor Red
    exit 1
}
Write-Host "[1/3] MongoDB 连接正常 (127.0.0.1:27017)" -ForegroundColor Green

# ---------- 2. 后端 ----------
$Python = Resolve-Python
$HealthUrl = "http://127.0.0.1:$BackendPort/api/health"
if (Test-Http $HealthUrl 2) {
    Write-Host "[2/3] 后端已在运行：http://127.0.0.1:$BackendPort" -ForegroundColor Green
} else {
    Stop-ByPidFile $BackendPidFile
    $outLog = Join-Path $Logs "backend.out.log"
    $errLog = Join-Path $Logs "backend.err.log"
    Write-Host "[2/3] 启动后端（uvicorn ${BackendHost}:$BackendPort）..." -ForegroundColor Cyan
    $env:NF_API_PORT = "$BackendPort"
    $backend = Start-Process -FilePath $Python `
        -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "$BackendHost", "--port", "$BackendPort", "--log-level", "info") `
        -WorkingDirectory (Join-Path $Root "backend") `
        -RedirectStandardOutput $outLog -RedirectStandardError $errLog `
        -WindowStyle Hidden -PassThru
    Set-Content -Path $BackendPidFile -Value $backend.Id -Encoding ascii
    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 750
        if (Test-Http $HealthUrl 2) { $ready = $true; break }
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
    Write-Host "[3/3] 未找到 frontend/package.json，跳过前端启动（后端已在 http://127.0.0.1:$BackendPort 提供 API）" -ForegroundColor Yellow
} elseif (Test-Http $DevUrl 2) {
    Write-Host "[3/3] 前端开发服务已在运行：$DevUrl" -ForegroundColor Green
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
    if (-not (Test-Path (Join-Path $FrontendDir "dist\index.html"))) {
        Write-Host "[3/3] 构建前端生产包（npm run build）..." -ForegroundColor Cyan
        Push-Location $FrontendDir
        & cmd.exe /c "npm run build" *> (Join-Path $Logs "npm-build.log")
        $buildCode = $LASTEXITCODE
        Pop-Location
        if ($buildCode -ne 0) { Write-Host "[警告] 前端构建失败，详见 $(Join-Path $Logs 'npm-build.log')；后端 API 仍可用" -ForegroundColor Yellow }
    }
    Stop-ByPidFile $FrontendPidFile
    $fOut = Join-Path $Logs "frontend.out.log"
    $fErr = Join-Path $Logs "frontend.err.log"
    Write-Host "[3/3] 启动前端开发服务（http://127.0.0.1:$FrontendPort，/api 代理到 $BackendPort）..." -ForegroundColor Cyan
    $frontend = Start-Process -FilePath "cmd.exe" `
        -ArgumentList @("/c", "npm run dev -- --host 127.0.0.1 --port $FrontendPort --strictPort") `
        -WorkingDirectory $FrontendDir `
        -RedirectStandardOutput $fOut -RedirectStandardError $fErr `
        -WindowStyle Hidden -PassThru
    Set-Content -Path $FrontendPidFile -Value $frontend.Id -Encoding ascii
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
Write-Host " 前端界面（开发服务）： http://127.0.0.1:$FrontendPort/" -ForegroundColor White
Write-Host " 后端 API 文档：        http://127.0.0.1:$BackendPort/docs" -ForegroundColor White
Write-Host " 健康检查：             $HealthUrl" -ForegroundColor White
Write-Host " 日志目录：             $Logs" -ForegroundColor White
Write-Host " 停止服务：             scripts\stop.bat  （或 scripts\stop.ps1）" -ForegroundColor White
Write-Host "------------------------------------------------------------" -ForegroundColor Cyan
Write-Host "提示：前端构建产物存在时，后端 http://127.0.0.1:$BackendPort 也可直接访问界面。" -ForegroundColor DarkGray
