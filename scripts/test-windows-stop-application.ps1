#requires -Version 5.1
# packaging/windows/stop-application.ps1 against a fixture program. Runs on any
# PowerShell; only Windows lists real processes, elsewhere a list stands in.
param([string]$HelperShell = (Get-Process -Id $PID).Path)
$ErrorActionPreference = 'Stop'
# CI runs scripts with this on; the helper's exit codes are what is tested here.
$PSNativeCommandUseErrorActionPreference = $false
$windows = $env:OS -eq 'Windows_NT'
$helper = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../packaging/windows/stop-application.ps1'))
$root = Join-Path ([IO.Path]::GetTempPath()) ('cage-stop-' + [guid]::NewGuid().ToString('N'))
$checks = 0
$started = @()
function Check([bool]$Value, [string]$Message) { if (!$Value) { throw $Message }; $script:checks++ }
function Write-File([string]$Path, [string]$Value) {
    [IO.Directory]::CreateDirectory((Split-Path $Path -Parent)) | Out-Null
    [IO.File]::WriteAllText($Path, $Value)
}
$target = Join-Path $root 'installed application'
$state = Join-Path $root 'state'
$profileRoot = Join-Path $root 'profile'
$report = Join-Path $root 'report.txt'
$processes = Join-Path $root 'processes.json'
$backend = [IO.Path]::Combine($target, 'resources', 'cage.exe')
$saved = @{CLAUDE_CAGE_CONFIG = $env:CLAUDE_CAGE_CONFIG; CAGE_STOP_FIXTURE = $env:CAGE_STOP_FIXTURE}
function Build-Fixture([string]$Path) {
    [IO.Directory]::CreateDirectory((Split-Path $Path -Parent)) | Out-Null
    if ($windows) {
        $compiler = Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
        & $compiler /nologo /target:exe "/out:$Path" (Join-Path $PSScriptRoot 'windows-stop-fixture.cs') | Out-Host
        if ($LASTEXITCODE -ne 0) { throw 'The fixture program did not compile.' }
        return
    }
    Write-File $Path @'
#!/bin/sh
if [ "$1" = serve ]; then
  : > "$CAGE_STOP_FIXTURE/serving"
  while [ ! -e "$CAGE_STOP_FIXTURE/stop" ] || [ -e "$CAGE_STOP_FIXTURE/linger" ]; do sleep 0.05; done
  exit 0
fi
printf '%s|%s\n' "$*" "$CLAUDE_CAGE_CONFIG" >> "$CAGE_STOP_FIXTURE/handoffs"
answer="$CAGE_STOP_FIXTURE/answer-$(basename "$(dirname "$CLAUDE_CAGE_CONFIG")")"
[ -e "$answer" ] || answer="$CAGE_STOP_FIXTURE/answer"
text=$(cat "$answer")
[ "$text" = hang ] && exec sleep 600
case "$text" in *prepared*) : > "$CAGE_STOP_FIXTURE/stop";; esac
printf '%s\n' "$text"
case "$text" in *error*) exit 1;; esac
'@
    & chmod +x $Path
}
function Start-Server([string]$Path) {
    Remove-Item -LiteralPath (Join-Path $state 'serving'), (Join-Path $state 'stop') -ErrorAction SilentlyContinue
    $start = New-Object Diagnostics.ProcessStartInfo
    $start.FileName = $Path
    $start.Arguments = 'serve'
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $process = [Diagnostics.Process]::Start($start)
    $script:started += $process
    for ($i = 0; $i -lt 200 -and !(Test-Path -LiteralPath (Join-Path $state 'serving')); $i++) { Start-Sleep -Milliseconds 50 }
    if (!(Test-Path -LiteralPath (Join-Path $state 'serving'))) { throw 'The fixture service did not start.' }
    return $process
}
function Set-Answer([string]$Value, [string]$Id = '') {
    Get-ChildItem -LiteralPath $state -Filter 'answer-*' | Remove-Item
    Remove-Item -LiteralPath (Join-Path $state 'handoffs') -ErrorAction SilentlyContinue
    Write-File (Join-Path $state 'answer') '{"status":"prepared"}'
    Write-File (Join-Path $state $(if ($Id) { "answer-$Id" } else { 'answer' })) $Value
}
# Outside Windows the process list comes from a file; each entry must be alive.
$entry = $helper
function Invoke-Stop([int]$Expected = 0, [int]$ExitSeconds = 2, [int]$BackendSeconds = 30) {
    Remove-Item -LiteralPath $report -ErrorAction SilentlyContinue
    $arguments = @('-NoProfile', '-File', $entry) + $(if ($entry -ne $helper) { @($helper) } else { @() }) +
        @('-Target', $target, '-Report', $report, '-ExitSeconds', $ExitSeconds, '-BackendSeconds', $BackendSeconds)
    if ($windows) { $arguments = @('-ExecutionPolicy', 'Bypass') + $arguments }
    & $HelperShell @arguments | Out-Host
    $code = $LASTEXITCODE
    if ($code -ne $Expected) { throw "The stop helper returned $code, expected $Expected." }
    $script:checks++
    $bytes = [IO.File]::ReadAllBytes($report)
    Check ($bytes.Length -lt 2 -or $bytes[0] -ne 0xFF) 'The report starts with a byte order mark.'
    return [Text.Encoding]::Unicode.GetString($bytes)
}
function Handoffs { if (Test-Path -LiteralPath (Join-Path $state 'handoffs')) { Get-Content -LiteralPath (Join-Path $state 'handoffs') -Encoding UTF8 } }

try {
    [IO.Directory]::CreateDirectory($state) | Out-Null
    [IO.Directory]::CreateDirectory([IO.Path]::Combine($target, 'resources')) | Out-Null
    $env:CLAUDE_CAGE_CONFIG = Join-Path $profileRoot 'config.json'
    $env:CAGE_STOP_FIXTURE = $state
    if (!$windows) {
        $entry = Join-Path $root 'with-process-list.ps1'
        Write-File $processes '[]'
        Write-File $entry ((@'
function global:Get-CimInstance($ClassName, $Filter) {
    foreach ($item in @(Get-Content -LiteralPath 'PROCESSES' -Raw | ConvertFrom-Json)) {
        if ($Filter -notlike ("*Name='" + [IO.Path]::GetFileName($item.ExecutablePath) + "'*")) { continue }
        if (Get-Process -Id $item.ProcessId -ErrorAction SilentlyContinue) { $item }
    }
}
$rest = @($args | Select-Object -Skip 1)
$named = @{}
for ($i = 0; $i -lt $rest.Count; $i += 2) { $named[$rest[$i].TrimStart('-')] = $rest[$i + 1] }
$helper = $args[0]
& $helper @named
exit $LASTEXITCODE
'@).Replace('PROCESSES', $processes))
    }
    function Set-Processes($List) { if (!$windows) { Write-File $processes (ConvertTo-Json -InputObject @($List)) } }

    # A missing or damaged program leaves the decision to the file checks.
    Check ((Invoke-Stop -Expected 23) -eq '') 'A missing program reported processes.'
    Build-Fixture $backend

    Set-Answer '{"status":"prepared"}'
    Check ((Invoke-Stop) -eq '') 'A stopped application reported processes.'
    Check ((@(Handoffs) -join ';') -eq ('prepare-update --json|' + $env:CLAUDE_CAGE_CONFIG)) 'The helper did not ask the selected profile exactly once, without --stop.'

    # Each additional environment is asked through its own profile, default last.
    $id = '0123456789abcdef'
    foreach ($name in @($id, 'not-an-environment', 'fedcba9876543210')) { Write-File ([IO.Path]::Combine($profileRoot, 'vms', $name, 'vm.json')) ('{"version":1,"name":"' + [char]0x5F00 + [char]0x53D1 + '"}') }
    foreach ($name in @($id, 'not-an-environment')) { Write-File ([IO.Path]::Combine($profileRoot, 'vms', $name, 'control.json')) '{}' }
    Set-Answer '{"status":"prepared"}'
    Check ((Invoke-Stop) -eq '') 'Stopped environments reported processes.'
    $asked = @(Handoffs)
    Check ($asked.Count -eq 2 -and $asked[0] -eq ('prepare-update --json|' + [IO.Path]::Combine($profileRoot, 'vms', $id, 'config.json')) -and
        $asked[1] -eq ('prepare-update --json|' + $env:CLAUDE_CAGE_CONFIG)) ('Unexpected handoffs: ' + ($asked -join ';'))

    Set-Answer '{"status":"stop_required","message":"busy"}' $id
    Check ((Invoke-Stop -Expected 20) -eq ('[' + [char]0x5F00 + [char]0x53D1 + ']')) 'A running environment was not named.'
    Check ((@(Handoffs)).Count -eq 1) 'The default environment was asked although another one still runs.'
    Set-Answer '{"status":"stop_required","message":"busy"}' 'profile'
    Check ((Invoke-Stop -Expected 20) -eq '') 'The default environment has no name.'

    Write-File ([IO.Path]::Combine($target, 'resources', 'client-only')) ''
    Set-Answer '{"status":"prepared"}'
    $null = Invoke-Stop
    Check ((@(Handoffs)).Count -eq 1) 'A client-only application was asked about local environments.'
    Remove-Item -LiteralPath ([IO.Path]::Combine($target, 'resources', 'client-only'))
    Remove-Item -LiteralPath (Join-Path $profileRoot 'vms') -Recurse

    $refusal = -join @([char]0x73AF, [char]0x5883)
    Set-Answer ('{"status":"error","message":"' + $refusal + '\r\n' + ('x' * 900) + '"}')
    $text = Invoke-Stop -Expected 21
    Check ($text.StartsWith($refusal + ' x') -and $text.Length -eq 400) 'The refusal was not one bounded line.'
    Set-Answer 'not json'
    Check ((Invoke-Stop -Expected 23) -eq '') 'An unusable answer was not recognized.'
    Set-Answer 'hang'
    $watch = [Diagnostics.Stopwatch]::StartNew()
    Check ((Invoke-Stop -Expected 23 -BackendSeconds 1) -eq '') 'A silent program was not abandoned.'
    Check ($watch.Elapsed.TotalSeconds -lt 20) 'A silent program blocked the installer.'

    # The controller that agreed ends by itself while the helper waits.
    Set-Answer '{"status":"prepared"}'
    $server = Start-Server $backend
    Set-Processes @(@{ProcessId = $server.Id; ExecutablePath = $backend})
    Check ((Invoke-Stop -ExitSeconds 15) -eq '') 'A leaving controller was reported.'
    Check ($server.WaitForExit(5000)) 'The controller did not leave.'

    # Whatever remains is named and left alone.
    Write-File (Join-Path $state 'linger') ''
    $other = [IO.Path]::Combine($root, 'another installation', 'resources', 'cage.exe')
    Build-Fixture $other
    $server = Start-Server $backend
    $foreign = Start-Server $other
    Set-Processes @(@{ProcessId = $server.Id; ExecutablePath = $backend}, @{ProcessId = $foreign.Id; ExecutablePath = $other})
    Check ((Invoke-Stop) -eq "cage.exe (PID $($server.Id))") 'The remaining process was not reported exactly.'
    Check (!$server.HasExited) 'Reporting ended a process.'

    # A virtual machine process has its own answer.
    $machine = [IO.Path]::Combine($target, 'resources', 'runtime', 'qemu', 'qemu-system-x86_64.exe')
    Build-Fixture $machine
    $guest = Start-Server $machine
    Set-Processes @(@{ProcessId = $server.Id; ExecutablePath = $backend}, @{ProcessId = $guest.Id; ExecutablePath = $machine})
    Set-Answer '{"status":"prepared"}'
    Check ((Invoke-Stop -Expected 22) -eq "qemu-system-x86_64.exe (PID $($guest.Id))") 'The virtual machine was not reported.'
    Check (!$guest.HasExited -and !$server.HasExited -and !$foreign.HasExited) 'The helper ended a process.'
    Write-Output "Stopping an installed application: $checks checks passed."
} finally {
    foreach ($process in $started) { try { if (!$process.HasExited) { $process.Kill(); $null = $process.WaitForExit(5000) } } catch { } }
    foreach ($name in $saved.Keys) { [Environment]::SetEnvironmentVariable($name, $saved[$name]) }
    if (Test-Path -LiteralPath $root) { Remove-Item -LiteralPath $root -Recurse -Force }
}
