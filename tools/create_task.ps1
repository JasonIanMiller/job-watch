<#
Creates the job-watch scheduled task, DISABLED.

  .\tools\create_task.ps1            shows the exact task definition; creates nothing
  .\tools\create_task.ps1 -Create    registers it, disabled

It never enables or starts the task, and never asks for or stores a password
(the task runs as you, only while you are signed in). Enabling it starts the
watch: do that yourself, in Task Scheduler (see the README).
The no-console launcher is the venv's pythonw.exe.
#>
[CmdletBinding()]
param([switch]$Create)

$ErrorActionPreference = 'Stop'
$taskName = 'job-watch'
$build    = Split-Path -Parent $PSScriptRoot
$pythonw  = Join-Path $env:LOCALAPPDATA 'job-watch\venv\Scripts\pythonw.exe'
$user     = [Security.Principal.WindowsIdentity]::GetCurrent().Name

if (-not (Test-Path -LiteralPath $pythonw)) { throw "pythonw.exe not found at $pythonw (set up the venv first: see the README)" }

$xml = (Get-Content -LiteralPath (Join-Path $PSScriptRoot 'job_watch_task.xml') -Raw -Encoding UTF8)
$escape = { param($text) [Security.SecurityElement]::Escape($text) }   # a path may hold an &
$xml = $xml.Replace('{USER}', (& $escape $user)).Replace('{PYTHONW}', (& $escape $pythonw)).Replace('{BUILD}', (& $escape $build))

Write-Host "Task name: $taskName (created Disabled)"
Write-Host $xml

if (-not $Create) {
    Write-Host "`nNothing was created. Add -Create to register it (disabled)."
    return
}

if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    throw "Task '$taskName' already exists; not changing it."
}
Register-ScheduledTask -TaskName $taskName -Xml $xml | Out-Null

$task = Get-ScheduledTask -TaskName $taskName
if ($task.State -ne 'Disabled') {
    Disable-ScheduledTask -TaskName $taskName | Out-Null
    Write-Warning 'The task registered as enabled; disabled it.'
    $task = Get-ScheduledTask -TaskName $taskName
}
Write-Host "Registered '$taskName'. State: $($task.State). It will not run until you enable it."
