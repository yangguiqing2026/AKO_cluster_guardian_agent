# ============================================================
# AKO_cluster_guardian_agent — 启动脚本（WO-006 单实例锁感知）
# 依据: AKO_guardian_single_instance_lock_whitepaper_v1.0.0
#   §6.7 退出码 0=正常 / 2=锁获取失败 / 3=撞锁让位 / 4=拒接管
#   §6.8 强接须显式双参 --force-takeover --yes
# 用法:
#   powershell -ExecutionPolicy Bypass -File .\start_guardian.ps1                      # 正常启动（撞锁即让位）
#   powershell -ExecutionPolicy Bypass -File .\start_guardian.ps1 -CheckLock           # 只读预检（0=可拉起 / 3=已有人在岗）
#   powershell -ExecutionPolicy Bypass -File .\start_guardian.ps1 -ForceTakeover       # 打印 incumbent dump 后退出（不接管，exit 4）
#   powershell -ExecutionPolicy Bypass -File .\start_guardian.ps1 -ForceTakeover -Yes  # 显式强接（前台执行，可见退出码）
# Author: AKO_studio
# ============================================================
param(
    [switch]$CheckLock,
    [switch]$ForceTakeover,
    [switch]$Yes,
    [string]$Python = "D:\AKO\ako_agent_env\Scripts\python.exe",
    [int]$PatrolIntervalSeconds = 0
)
$ErrorActionPreference = "Stop"
$Repo = $PSScriptRoot
$Main = Join-Path $Repo "main.py"
if (-not (Test-Path $Main)) { Write-Error "[start_guardian] main.py 不存在: $Main"; exit 2 }
if (-not (Test-Path $Python)) { Write-Error "[start_guardian] Python 解释器不存在: $Python"; exit 2 }

$env:PYTHONIOENCODING = "utf-8"      # 中文日志/告警统一 UTF-8，避免重定向乱码

if ($CheckLock) {
    & $Python $Main --check-lock
    exit $LASTEXITCODE
}

$cmdArgs = @("-u", $Main, "--mode", "daemon", "--parent", "ako_hub",
             "--patrol-interval-seconds", "$PatrolIntervalSeconds")
if ($ForceTakeover) { $cmdArgs += "--force-takeover" }
if ($Yes) { $cmdArgs += "--yes" }

if ($ForceTakeover) {
    # 强接路径前台执行：直接可见 §6.7 退出码（0=接管成功 / 4=拒接管 / 2=失败）
    & $Python @cmdArgs
    exit $LASTEXITCODE
}

$LogDir = Join-Path $Repo "logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }
$OutLog = Join-Path $LogDir "guardian_daemon_out.log"
$ErrLog = Join-Path $LogDir "guardian_daemon_err.log"
Start-Process -FilePath $Python -ArgumentList $cmdArgs -WorkingDirectory $Repo `
    -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog -NoNewWindow
Write-Host "[start_guardian] launched: $Python $($cmdArgs -join ' ')"
Write-Host "[start_guardian] logs: $OutLog / $ErrLog"
Write-Host "[start_guardian] 单实例锁: 若现场已有在岗实例，本进程将以 exit 3 让位（见日志 COLLISION 行）"
