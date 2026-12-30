<#
.SYNOPSIS
    注册或卸载 Windows 任务计划程序（原生本地定时运行 TrendRadar，免 Docker / 免 7 天签到 / 零队列延迟）
.DESCRIPTION
    定时策略（自动兼容美东冬令时 EST 与夏令时 EDT，全部由 timeline.yaml 的 America/New_York 窗口与 once 去重把关）：
    1. TrendRadar-PreMarket-EDT  : 周一至周五 北京时间 20:30（对应美东夏令时 08:30，冬令时 07:30 自动跳过晨报）
    2. TrendRadar-PreMarket-EST  : 周一至周五 北京时间 21:15（对应美东冬令时 08:15 准点推盘前晨报；夏令时 09:15 已推过则 once 跳过）
    3. TrendRadar-UrgentMonitor  : 每 2 小时一次（全天候 P0 紧急事件实时监控）
.EXAMPLE
    .\scripts\install_local_tasks.ps1
    .\scripts\install_local_tasks.ps1 -Uninstall
#>
param(
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Runner = Join-Path $RepoRoot "scripts\run_local_silent.vbs"
$TaskNames = @("TrendRadar-PreMarket-EDT", "TrendRadar-PreMarket-EST", "TrendRadar-UrgentMonitor")

if ($Uninstall) {
    foreach ($t in $TaskNames) {
        schtasks.exe /Delete /TN $t /F 2>$null | Out-Null
        Write-Host "已卸载计划任务: $t"
    }
    exit 0
}

$EnvFile = Join-Path $RepoRoot ".env.local"
if (-not (Test-Path $EnvFile)) {
    Write-Warning "尚未找到 $EnvFile 。请先复制 .env.local.example 为 .env.local 并填入 BARK_URL 与 AI_API_KEY。"
}

# 使用 wscript.exe + SW_HIDE 静默拉起，彻底消除 PowerShell 弹窗与游戏抢焦点
$Action = "wscript.exe //B //Nologo `"$Runner`""

# 1. 美东夏令时盘前准点（北京时间 20:30 = EDT 08:30）
schtasks.exe /Create /F /TN "TrendRadar-PreMarket-EDT" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 20:30 /TR $Action | Out-Null
# 2. 美东冬令时盘前准点（北京时间 21:15 = EST 08:15）
schtasks.exe /Create /F /TN "TrendRadar-PreMarket-EST" /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 21:15 /TR $Action | Out-Null
# 3. 每 2 小时 P0 紧急事件增量监控
schtasks.exe /Create /F /TN "TrendRadar-UrgentMonitor" /SC HOURLY /MO 2 /ST 00:10 /TR $Action | Out-Null

Write-Host "✅ 已注册 3 个本地 Windows 定时任务（免 Docker / 免 7 天签到）："
foreach ($t in $TaskNames) {
    schtasks.exe /Query /TN $t /FO LIST | Select-String -Pattern "TaskName|Next Run Time|Status"
}
