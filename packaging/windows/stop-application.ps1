#requires -Version 5.1
# Lets an installed Super Cage release its program files before they change.
# Quitting the window keeps the controller of every local environment running,
# so the installer asks each one to leave through the installed program's own
# update handoff. A controller refuses while its environment has work; nothing
# here stops an environment or ends a process.
#
# Exit codes: 0 every controller left (the report lists processes that did not),
# 20 an environment still runs (its name), 21 the program refused (its reason),
# 22 a virtual machine process remains, 23 the program gave no usable answer.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Target,
    [Parameter(Mandatory)][string]$Report,
    [int]$BackendSeconds = 90,
    # A window that just quit may spend 15 seconds locking its environments.
    [int]$ExitSeconds = 20
)
$ErrorActionPreference = 'Stop'
$backend = [IO.Path]::Combine($Target, 'resources', 'cage.exe')
$background = @('cage.exe', 'cage-attach.exe', 'mihomo.exe' | ForEach-Object { [IO.Path]::Combine($Target, 'resources', $_) })
$machine = @([IO.Path]::Combine($Target, 'resources', 'runtime', 'qemu', 'qemu-system-x86_64.exe'))

function Complete([int]$Code, [string]$Text) {
    # One bounded line: the installer reads it into a single string.
    $line = ($Text -replace '[\x00-\x1f]+', ' ').Trim()
    if ($line.Length -gt 400) { $line = $line.Substring(0, 400) }
    [IO.File]::WriteAllText($Report, $line, (New-Object Text.UnicodeEncoding($false, $false)))
    exit $Code
}

# Every local environment has its own profile and controller. The program's
# default profile is the default environment; the rest are in its vms folder.
function Get-Environments {
    $environments = @()
    if (!(Test-Path -LiteralPath ([IO.Path]::Combine($Target, 'resources', 'client-only')))) {
        $config = $env:CLAUDE_CAGE_CONFIG
        if (!$config) { $config = [IO.Path]::Combine([Environment]::GetFolderPath('UserProfile'), '.claude-cage', 'config.json') }
        $folder = [IO.Path]::Combine([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($config)), 'vms')
        if (Test-Path -LiteralPath $folder -PathType Container) {
            foreach ($entry in Get-ChildItem -LiteralPath $folder -Directory -Force) {
                if ($entry.Name -notmatch '^[0-9a-f]{8,64}$' -or ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) { continue }
                if (!(Test-Path -LiteralPath (Join-Path $entry.FullName 'control.json') -PathType Leaf)) { continue }
                $name = $entry.Name
                try { $name = [string](Get-Content -LiteralPath (Join-Path $entry.FullName 'vm.json') -Raw -Encoding UTF8 | ConvertFrom-Json).name } catch { }
                $environments += @{name = $name; config = (Join-Path $entry.FullName 'config.json')}
            }
        }
    }
    # Last, because it also ends the desktop connection service.
    $environments += @{name = ''; config = ''}
    return ,$environments
}

function Invoke-Handoff([string]$Config) {
    $start = New-Object Diagnostics.ProcessStartInfo
    $start.FileName = $backend
    $start.Arguments = 'prepare-update --json'
    $start.WorkingDirectory = [IO.Path]::GetTempPath()
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = [Text.Encoding]::UTF8
    if ($Config) { $start.EnvironmentVariables['CLAUDE_CAGE_CONFIG'] = $Config }
    $process = $null
    try {
        $process = [Diagnostics.Process]::Start($start)
        $output = $process.StandardOutput.ReadToEndAsync()
        $null = $process.StandardError.ReadToEndAsync()
        if (!$process.WaitForExit($BackendSeconds * 1000)) {
            # Only this request ends; the controller it asked keeps running.
            $process.Kill()
            $process.WaitForExit()
            return @{status = 'unusable'; message = ''}
        }
        if (!$output.Wait(5000)) { return @{status = 'unusable'; message = ''} }
        $answer = $output.Result | ConvertFrom-Json
        return @{status = [string]$answer.status; message = [string]$answer.message}
    } catch {
        # A missing, damaged or very old program. The file checks decide.
        return @{status = 'unusable'; message = ''}
    } finally { if ($process) { $process.Dispose() } }
}

# One spelling for a path that Windows may report with short folder names.
$files = $null
try { $files = New-Object -ComObject Scripting.FileSystemObject } catch { }
function Get-Canonical([string]$Path) {
    if ($files) { try { return [string]$files.GetFile($Path).ShortPath } catch { } }
    return $Path
}

# The image path, not the name: another installation's processes do not count.
function Get-Running([string[]]$Paths) {
    $known = @($Paths | ForEach-Object { Get-Canonical $_ })
    $filter = (@($Paths | ForEach-Object { "Name='" + [IO.Path]::GetFileName($_) + "'" })) -join ' OR '
    try { return ,@(Get-CimInstance -ClassName Win32_Process -Filter $filter | Where-Object { $_.ExecutablePath -and $known -contains (Get-Canonical $_.ExecutablePath) }) }
    catch { return ,@() }
}

function Format-Running($Processes) {
    return (@($Processes | ForEach-Object { [IO.Path]::GetFileName($_.ExecutablePath) + ' (PID ' + $_.ProcessId + ')' })) -join ', '
}

function Wait-Background([int]$Seconds) {
    $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
    while ($true) {
        $running = Get-Running $background
        if ($running.Count -eq 0 -or [DateTime]::UtcNow -ge $deadline) { return ,$running }
        Start-Sleep -Milliseconds 300
    }
}

$usable = $true
foreach ($environment in (Get-Environments)) {
    $answer = Invoke-Handoff $environment.config
    switch ($answer.status) {
        'prepared' { }
        'stop_required' { Complete 20 $(if ($environment.name) { '[' + $environment.name + ']' }) }
        'error' { Complete 21 $answer.message }
        default { $usable = $false }
    }
}
$left = Wait-Background $ExitSeconds
$machines = Get-Running $machine
if ($machines.Count) { Complete 22 (Format-Running $machines) }
if (!$usable) { Complete 23 (Format-Running $left) }
Complete 0 (Format-Running $left)
