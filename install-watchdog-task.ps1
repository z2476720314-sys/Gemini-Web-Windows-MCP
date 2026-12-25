# 注册/卸载 Gemini Web Windows MCP 看门狗的开机自启计划任务。
#
# 用法（需要当前用户权限，无需管理员）：
#   powershell -NoProfile -ExecutionPolicy Bypass -File install-watchdog-task.ps1
#   powershell -NoProfile -ExecutionPolicy Bypass -File install-watchdog-task.ps1 -Remove

[CmdletBinding()]
param(
    [switch]$Remove,
    [string]$TaskName = 'GeminiWebWindowsMCP-Watchdog'
)

$ErrorActionPreference = 'Stop'
# $PSScriptRoot is populated during parameter binding; $MyInvocation.MyCommand.Path
# is still $null there, which made Join-Path fail under `powershell -File`.
$install = $PSScriptRoot
if (-not $install) {
    $install = Split-Path -Parent $MyInvocation.MyCommand.Path
}
$silent = Join-Path $install 'watchdog-silent.vbs'

if ($Remove) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "已删除计划任务: $TaskName"
    }
    else {
        Write-Host "计划任务不存在: $TaskName"
    }
    return
}

if (-not (Test-Path -LiteralPath $silent)) {
    throw "未找到 watchdog-silent.vbs: $silent"
}

# 由当前用户的登录会话触发，避免以 SYSTEM 身份运行时拿不到用户的 SSH Agent 与桌面会话。
#
# 直接用 pythonw.exe 运行控制面的 `start`：pythonw 是 GUI 子系统程序，
# Windows 不会为它创建控制台，登录时零窗口。若改用 watchdog.cmd 或 wscript，
# 前者必然闪一个 cmd 黑框，后者依赖 ANSI 编码解析 .vbs，都更脆弱。
$pythonw = Join-Path $install '.runtime\service-venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw)) {
    throw "未找到 pythonw.exe: $pythonw"
}
$action = New-ScheduledTaskAction -Execute $pythonw `
    -Argument ('-B "{0}" start --no-wait' -f (Join-Path $install 'watchdog_ctl.py')) `
    -WorkingDirectory $install
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Hours 0)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal `
    -Description 'Keeps the local Gemini Web Windows MCP bridge (127.0.0.1:18768) alive, windowless.' `
    -Force | Out-Null

Write-Host "已注册计划任务: $TaskName"
Get-ScheduledTask -TaskName $TaskName |
    Select-Object TaskName, State, @{n = 'Trigger'; e = { $_.Triggers.CimClass.CimClassName } } |
    Format-List
