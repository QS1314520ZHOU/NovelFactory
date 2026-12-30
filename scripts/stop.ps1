# Novel Factory 一键停止脚本（Windows / PowerShell）
$ErrorActionPreference = "SilentlyContinue"
$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8

$Root = Split-Path -Parent $PSScriptRoot
$Data = Join-Path $Root "data"

function Stop-Tree([string]$Name, [string]$PidFile, [int]$Port, [string]$MatchPattern) {
    $stopped = $false
    if (Test-Path $PidFile) {
        $line = (Get-Content $PidFile | Select-Object -First 1)
        if ($line) {
            # PID 文件格式 pid|进程名|启动时间Ticks；校验身份防 PID 复用误杀
            $parts = $line -split "\|"
            $procId = $parts[0]
            $proc = Get-Process -Id ([int]$procId) -ErrorAction SilentlyContinue
            $identityOk = [bool]$proc
            if ($proc -and $parts.Count -ge 2 -and $parts[1] -and $proc.ProcessName -ne $parts[1]) {
                $identityOk = $false
            }
            if ($proc -and $parts.Count -ge 3 -and $parts[2]) {
                try { if ($proc.StartTime.Ticks -ne [int64]$parts[2]) { $identityOk = $false } } catch {}
            }
            if ($proc -and $identityOk) {
                & taskkill.exe /PID ([int]$procId) /T /F *> $null
                Write-Host "[停止] $Name 进程树已终止（PID $procId）" -ForegroundColor Green
                $stopped = $true
            } elseif ($proc) {
                Write-Host "[警告] PID $procId 身份不匹配（疑似复用），未终止" -ForegroundColor Yellow
            }
        }
        Remove-Item $PidFile -Force
    }
    # 兜底：仅当占用端口的进程命令行匹配本系统特征时才清理，避免误杀其它程序
    if (-not $stopped -and $Port -gt 0) {
        $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conns) {
            if ($c.OwningProcess -gt 0) {
                $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
                $cmd = if ($p -and $p.CommandLine) { $p.CommandLine.ToLower() } else { "" }
                if ($MatchPattern -and $cmd.Contains($MatchPattern.ToLower())) {
                    & taskkill.exe /PID $c.OwningProcess /T /F *> $null
                    Write-Host "[停止] 已清理占用端口 $Port 的残留进程（PID $($c.OwningProcess)）" -ForegroundColor Yellow
                    $stopped = $true
                } else {
                    Write-Host "[警告] 端口 $Port 被其它程序占用（PID $($c.OwningProcess)），未自动终止" -ForegroundColor DarkYellow
                }
            }
        }
    }
    if (-not $stopped) { Write-Host "[跳过] $Name 未在运行" -ForegroundColor DarkGray }
}

Write-Host "正在停止 Novel Factory 服务..." -ForegroundColor Cyan
$BackendPort = if ($env:NF_API_PORT) { [int]$env:NF_API_PORT } else { 8010 }
$FrontendPort = if ($env:NF_FRONTEND_PORT) { [int]$env:NF_FRONTEND_PORT } else { 5173 }
Stop-Tree "前端开发服务" (Join-Path $Data "frontend.pid") $FrontendPort "vite"
Stop-Tree "后端服务" (Join-Path $Data "backend.pid") $BackendPort "app.main:app"

# 清理 Vite 可能残留的子进程（仅清理命令行包含本目录的 node 进程）
Get-CimInstance Win32_Process -Filter "Name='node.exe'" | Where-Object {
    $_.CommandLine -and $_.CommandLine.ToLower().Contains("novelfactory\frontend")
} | ForEach-Object {
    & taskkill.exe /PID $_.ProcessId /T /F *> $null
    Write-Host "[停止] 已清理前端 node 子进程（PID $($_.ProcessId)）" -ForegroundColor Yellow
}

Write-Host "已完成停止操作。" -ForegroundColor Green
