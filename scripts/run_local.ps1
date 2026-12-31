<#
.SYNOPSIS
    本地运行 TrendRadar（自动加载 .env.local 与 Windows 系统代理，写入按日日志）
.EXAMPLE
    .\scripts\run_local.ps1
    .\scripts\run_local.ps1 -ForceMorningBrief -DryRun
    .\scripts\run_local.ps1 -ForceMorningBrief
#>
param(
    [switch]$ForceMorningBrief,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $RepoRoot ".env.local"
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$LogDir = Join-Path $RepoRoot "output\logs"

if (-not (Test-Path $PythonExe)) {
    throw "未找到虚拟环境 Python: $PythonExe。请先在仓库目录运行 uv sync --frozen --no-dev。"
}

# 1. 加载 .env.local（若存在）
if (Test-Path $EnvFile) {
    foreach ($line in Get-Content -Path $EnvFile -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $parts = $trimmed -split "=", 2
        if ($parts.Length -eq 2) {
            $key = $parts[0].Trim()
            $val = $parts[1].Trim().Trim('"').Trim("'")
            if ($key -and $val) {
                [Environment]::SetEnvironmentVariable($key, $val, "Process")
            }
        }
    }
}

# 2. 若未显式设置代理，检测 Windows 系统代理端口是否真实存活；仅在代理存活时继承
#    （避免用户关闭 VPN 后还指向死端口，导致连国内热榜/DeepSeek/Bark 也跟着报错）
if (-not $env:HTTP_PROXY -and -not $env:HTTPS_PROXY) {
    try {
        $ie = Get-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings" -ErrorAction SilentlyContinue
        if ($ie -and $ie.ProxyEnable -eq 1 -and $ie.ProxyServer) {
            $raw = $ie.ProxyServer.Trim()
            $hp = ($raw -replace "^https?://", "") -split ":"
            $proxyAlive = $false
            if ($hp.Length -eq 2) {
                $tcp = New-Object System.Net.Sockets.TcpClient
                try {
                    $iar = $tcp.BeginConnect($hp[0], [int]$hp[1], $null, $null)
                    if ($iar.AsyncWaitHandle.WaitOne(400, $false) -and $tcp.Connected) {
                        $proxyAlive = $true
                    }
                } finally {
                    $tcp.Close()
                }
            }
            if ($proxyAlive) {
                $proxy = if ($raw -match "^https?://") { $raw } else { "http://$raw" }
                $env:HTTP_PROXY = $proxy
                $env:HTTPS_PROXY = $proxy
            }
        }
    } catch {}
}

# 3. 本地默认运行参数（静默后台：禁止自动弹出浏览器窗口）
if (-not $env:STORAGE_BACKEND) { $env:STORAGE_BACKEND = "local" }
if (-not $env:TRENDRADAR_NO_BROWSER) { $env:TRENDRADAR_NO_BROWSER = "true" }
$env:LITELLM_LOCAL_MODEL_COST_MAP = "True"
$env:PYTHONUTF8 = "1"

if ($ForceMorningBrief) { $env:TRENDRADAR_FORCE_PERIOD = "morning_brief" } else { $env:TRENDRADAR_FORCE_PERIOD = "" }
if ($DryRun) { $env:TRENDRADAR_DRY_RUN = "true" } else { $env:TRENDRADAR_DRY_RUN = "" }

# 4. 校验关键密钥（非 DryRun 模式下提醒缺项）
$missing = @()
if (-not $env:AI_API_KEY) { $missing += "AI_API_KEY" }
if (-not $DryRun -and -not $env:BARK_URL) { $missing += "BARK_URL" }
if ($missing.Count -gt 0) {
    Write-Warning "缺少本地环境变量: $($missing -join ', ')。请复制 .env.local.example 为 .env.local 并填写密钥。"
    if (-not $DryRun) { exit 2 }
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LogFile = Join-Path $LogDir ("local_run_" + (Get-Date -Format "yyyy-MM-dd") + ".log")
$Stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss zzz"

Push-Location $RepoRoot
try {
    "========== [$Stamp] Start TrendRadar (ForceMorning=$ForceMorningBrief, DryRun=$DryRun, Proxy=$($env:HTTP_PROXY)) ==========" | Out-File -FilePath $LogFile -Append -Encoding UTF8
    & $PythonExe -m trendradar 2>&1 | ForEach-Object {
        $line = $_.ToString()
        $line | Out-File -FilePath $LogFile -Append -Encoding UTF8
        if ($Host.Name -ne "Default Host" -or [Environment]::UserInteractive) { Write-Output $line }
    }
    $exitCode = $LASTEXITCODE
    "========== [$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz')] ExitCode=$exitCode ==========" | Out-File -FilePath $LogFile -Append -Encoding UTF8
    exit $exitCode
} finally {
    Pop-Location
}
