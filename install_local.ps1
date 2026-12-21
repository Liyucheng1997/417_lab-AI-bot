# 改完代码直接换掉本机安装的版本，不经过 GitHub（上传再下载太慢）：
#   powershell -ExecutionPolicy Bypass -File install_local.ps1 [-SkipBuild]
# 打包（只打更新包）→ 让正在运行的 Bot 退出 → 静默装上 → 装完自动重新启动。
# 和面板里「检查更新」走的是同一个安装程序，所以配置、记忆、数据都不动。要发给别人用，还是走 release.ps1。
param([switch]$SkipBuild)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$version = & .venv\Scripts\python.exe -c "from bot import __version__; print(__version__)"
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{a9a03756-f716-4761-b240-ac35908a24d8}_is1'
$app = (Get-ItemProperty $key -ErrorAction SilentlyContinue).'Inno Setup: App Path'
if (-not $app) { throw '这台电脑上还没装过 Bot：先用完整安装包装一次（build_exe.ps1 打出来的 MyAIBot-Setup）' }

if (-not $SkipBuild) { & "$PSScriptRoot\build_exe.ps1" -UpdateOnly }
$pkg = "dist\MyAIBot-Update-v$version.exe"
if (-not (Test-Path $pkg)) { throw "缺少 $pkg，先运行 build_exe.ps1" }

$exe = Join-Path $app 'MyAIBot.exe'
function Get-Bot { Get-Process MyAIBot -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe } }
if (Get-Bot) {
    # 1.16.1 起认 --quit，会好好退出（先停语音、停手头的任务）。更早的版本不认，8 秒后还在就直接结束它
    Start-Process $exe -ArgumentList '--quit'
    for ($i = 0; $i -lt 16 -and (Get-Bot); $i++) { Start-Sleep -Milliseconds 500 }
    Get-Bot | ForEach-Object { & taskkill.exe /F /T /PID $_.Id | Out-Null }
}
# 不用 -Wait：它连安装程序启动的子进程（装完自动重启的 Bot）也一起等，Bot 不退出这个脚本就一直卡着
$p = Start-Process $pkg -ArgumentList '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/SP-', '/UPDATE' -PassThru
$null = $p.Handle   # 先拿住句柄，退出后才读得到 ExitCode
$p.WaitForExit()
if ($p.ExitCode -ne 0) { throw "安装程序没装成功（退出码 $($p.ExitCode)）" }
for ($i = 0; $i -lt 30 -and -not (Get-Bot); $i++) { Start-Sleep -Milliseconds 500 }
$now = (Get-Item $exe).VersionInfo.ProductVersion
$state = if (Get-Bot) { 'Bot 已重新启动' } else { 'Bot 没有自动启动，手动开一下' }
Write-Host "本机已换成 v$now（$app），$state"
