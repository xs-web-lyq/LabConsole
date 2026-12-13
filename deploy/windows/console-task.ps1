#Requires -RunAsAdministrator
param([Parameter(Mandatory=$true)][string]$Executable)
$ErrorActionPreference = 'Stop'
function Assert-ConsoleMaintenanceWindow {
    $active = Get-Process -ErrorAction Stop | Where-Object {
        $_.ProcessName -match '^(fluent\d*|fl\d*|fl_mpi\d*|cx\d*|runwb2|ansyswbu|ansyswbuhelper|hydra_pmi_proxy|mpiexec(\.hydra)?|mpirun|python(w|\d+(\.\d+)*)?|py|ipython)$'
    }
    if ($active) { throw '有计算或批处理进程，暂缓切换控制台服务。' }
}
Assert-ConsoleMaintenanceWindow
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$root = Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'LabConsole'
$runtime = [IO.Path]::GetFullPath((Join-Path $root 'runtime')).TrimEnd('\') + '\'
$exe = [IO.Path]::GetFullPath($Executable)
if (-not $exe.StartsWith($runtime, [StringComparison]::OrdinalIgnoreCase) -or -not (Test-Path -LiteralPath $exe) -or [IO.Path]::GetFileName($exe) -ne 'LabConsole.exe') { throw '本机支持程序路径无效' }
$task = Get-ScheduledTask -TaskName 'LabConsolePortable' -ErrorAction SilentlyContinue
if ($task) {
    foreach ($action in $task.Actions) {
        $existing = [IO.Path]::GetFullPath($action.Execute)
        if (-not $existing.StartsWith($runtime, [StringComparison]::OrdinalIgnoreCase)) { throw '同名任务属于其他程序' }
    }
    Assert-ConsoleMaintenanceWindow
    Stop-ScheduledTask -TaskName 'LabConsolePortable'
    $deadline = (Get-Date).AddSeconds(25)
    while ((Get-ScheduledTask -TaskName 'LabConsolePortable').State -eq 'Running' -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
    if ((Get-ScheduledTask -TaskName 'LabConsolePortable').State -eq 'Running') { throw '旧服务未退出，请稍后重试修复' }
}
# A one-file EXE runs as launcher + worker; stopping the task ends only the launcher,
# and an orphaned worker would keep the pipe so the new service cannot start.
$leftover = @(Get-CimInstance Win32_Process -Filter "Name = 'LabConsole.exe'" | Where-Object {
    $_.ExecutablePath -and ([IO.Path]::GetFullPath($_.ExecutablePath)).StartsWith($runtime, [StringComparison]::OrdinalIgnoreCase) -and $_.CommandLine -match '--host(\s|$)'
})
foreach ($process in $leftover) {
    $candidate = Get-Process -Id $process.ProcessId -ErrorAction SilentlyContinue
    if (-not $candidate) { continue }
    # Pin the handle before verifying the image. A recycled PID is insufficient.
    $null = $candidate.Handle
    if ($candidate.HasExited) { continue }
    if ($candidate.Path -ne $process.ExecutablePath -or
        [Math]::Abs(($candidate.StartTime - $process.CreationDate).TotalMilliseconds) -gt 1) {
        throw '旧后台身份变化，无法继续切换。'
    }
    $candidate.Kill()
}
$deadline = (Get-Date).AddSeconds(15)
while ((Get-Date) -lt $deadline -and @($leftover | Where-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue }).Count) { Start-Sleep -Milliseconds 300 }
$action = New-ScheduledTaskAction -Execute $exe -Argument '--host' -WorkingDirectory ([IO.Path]::GetDirectoryName($exe))
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$trigger = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = 'PT15S'
Register-ScheduledTask -TaskName 'LabConsolePortable' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description '开机自启：本机使用登记；每月结束后自动输出月报' -Force | Out-Null
$run = 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Run'
New-ItemProperty -Path $run -Name 'LabConsolePortable' -Value ('"' + $exe + '" --ui') -PropertyType String -Force | Out-Null
# Repair also re-enables a login entry that was disabled in Task Manager.
Remove-ItemProperty -Path 'HKLM:\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run' -Name 'LabConsolePortable' -ErrorAction SilentlyContinue
Start-ScheduledTask -TaskName 'LabConsolePortable'
$deadline = (Get-Date).AddSeconds(25)
while ((Get-Date) -lt $deadline) {
    $current = Get-ScheduledTask -TaskName 'LabConsolePortable'
    if ($current.State -eq 'Running') { break }
    Start-Sleep -Milliseconds 500
}
if ($current.State -ne 'Running') {
    $info = Get-ScheduledTaskInfo -TaskName 'LabConsolePortable'
    throw ('开机任务未启动，结果代码：' + $info.LastTaskResult + '。请检查 ProgramData\LabConsole\console.log')
}
