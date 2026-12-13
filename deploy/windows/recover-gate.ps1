#Requires -RunAsAdministrator
$ErrorActionPreference = 'Stop'
$root = Join-Path ([Environment]::GetFolderPath('CommonApplicationData')) 'LabConsole'
$file = Join-Path $root 'gate-state.json'
if (-not (Test-Path -LiteralPath $file)) { Write-Output '没有本程序的门禁配置'; exit 0 }
$plan = Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json
$prefix = 'SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\'
foreach ($entry in $plan.entries) {
    if ($entry.base -notin @(($prefix+'fluent.exe'), ($prefix+'runwb2.exe'))) { throw '备份目标路径无效' }
    if ($entry.key -notmatch ('^' + [regex]::Escape($entry.base) + '\\LabConsole_[0-9a-f]{16}$')) { throw '备份子项无效' }
    $key = 'Registry::HKEY_LOCAL_MACHINE\' + $entry.key
    $base = 'Registry::HKEY_LOCAL_MACHINE\' + $entry.base
    if (Test-Path -LiteralPath $key) {
        $properties = Get-ItemProperty -LiteralPath $key
        if ($properties.Debugger -and $properties.Debugger -ne $entry.debugger) { throw '启动规则已被其他程序修改，未覆盖' }
        if ($properties.FilterFullPath -and $properties.FilterFullPath -ne $entry.target) { throw '路径过滤已被其他程序修改，未删除' }
        if ($properties.LabConsoleOwner -ne 'v2') { throw '无法确认规则归属，未删除' }
        Remove-Item -LiteralPath $key -Force
    }
    $others = @(Get-ChildItem -LiteralPath $base -ErrorAction SilentlyContinue | Where-Object { (Get-ItemProperty -LiteralPath $_.PSPath).FilterFullPath })
    if ($others.Count -eq 0 -and (Get-ItemProperty -LiteralPath $base -Name UseFilter -ErrorAction SilentlyContinue).UseFilter -eq 1) {
        if ($null -eq $entry.previous_filter) {
            Remove-ItemProperty -LiteralPath $base -Name UseFilter -ErrorAction SilentlyContinue
        } else {
            $kind = switch ([int]$entry.previous_filter[1]) { 4 {'DWord'}; 1 {'String'}; default {throw '备份中的值类型不受支持'} }
            New-ItemProperty -LiteralPath $base -Name UseFilter -Value $entry.previous_filter[0] -PropertyType $kind -Force | Out-Null
        }
    }
}
'{}' | Set-Content -LiteralPath $file -Encoding UTF8
Write-Output '已解除本程序的 ANSYS 启动门禁。登记数据和正在运行的计算不受影响。'
