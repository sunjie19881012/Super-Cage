#requires -Version 5.1
param([string]$HelperShell = (Get-Process -Id $PID).Path, [switch]$InstallerSmoke)
$ErrorActionPreference = 'Stop'
$helper = Join-Path $PSScriptRoot '../packaging/windows/installation-files.ps1'
$root = Join-Path ([IO.Path]::GetTempPath()) ('cage-install-files-' + [guid]::NewGuid().ToString('N'))
$checks = 0
$windows = $env:OS -eq 'Windows_NT'
function Check([bool]$Value, [string]$Message) {
    if (!$Value) { throw $Message }
    $script:checks++
}
function Write-File([string]$Path, [string]$Value) {
    [IO.Directory]::CreateDirectory((Split-Path $Path -Parent)) | Out-Null
    [IO.File]::WriteAllText($Path, $Value)
}
function New-FileLink([string]$Path, [string]$Target) {
    if ($windows) {
        & cmd.exe /c mklink $Path.Replace('/', '\') $Target.Replace('/', '\') | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the isolated file link fixture.' }
    } else { [IO.File]::CreateSymbolicLink($Path, $Target) | Out-Null }
}
function Read-Link([string]$Path) {
    $entry = Get-Item -LiteralPath $Path -Force
    if ($windows) { return ([string]@($entry.Target)[0]).Replace('\', '/') }
    return $entry.LinkTarget
}
function Remove-TestTree([string]$Path) {
    foreach ($entry in Get-ChildItem -LiteralPath $Path -Force) {
        if (!$windows -and $entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            [IO.File]::Delete($entry.FullName)
        } elseif ($entry.Attributes -band [IO.FileAttributes]::Directory) {
            if (!($entry.Attributes -band [IO.FileAttributes]::ReparsePoint)) { Remove-TestTree $entry.FullName }
            [IO.Directory]::Delete($entry.FullName)
        } else { [IO.File]::Delete($entry.FullName) }
    }
}
function App([string]$Path, [string]$Version) {
    Write-File (Join-Path $Path 'Cage.install-id') 'io.github.lee-xeo.claude-cage'
    Write-File (Join-Path $Path 'program.txt') $Version
    Write-File (Join-Path $Path 'resources/customizable.txt') ('default-' + $Version)
    Write-File (Join-Path $Path 'Uninstall.exe') ('uninstaller-' + $Version)
    $files = @(Get-ChildItem -LiteralPath $Path -File -Recurse | ForEach-Object {
        @{path = $_.FullName.Substring($Path.TrimEnd('\','/').Length + 1).Replace('\', '/'); sha256 = (Get-FileHash $_.FullName).Hash.ToLowerInvariant()}
    })
    @{version = 1; files = $files} | ConvertTo-Json -Depth 4 | Set-Content (Join-Path $Path 'Cage.install-files.json')
}
function Invoke-Helper([string[]]$Arguments, [int]$Expected = 0, [switch]$WithoutFileHash) {
    $entry = $helper
    if ($WithoutFileHash) {
        $entry = Join-Path $root 'helper-without-filehash.ps1'
        Write-File $entry @'
$ErrorActionPreference = 'Stop'
function global:Get-FileHash { throw [Management.Automation.CommandNotFoundException]::new('Get-FileHash is intentionally unavailable in this native helper fixture.') }
$remaining = @($args | Select-Object -Skip 1)
& $args[0] @remaining
'@
        $Arguments = @($helper) + $Arguments
    }
    try {
        $ErrorActionPreference = 'Continue'
        $output = & $HelperShell -NoProfile -File $entry @Arguments 2>&1 | Out-String
    } finally { $ErrorActionPreference = 'Stop' }
    if ($LASTEXITCODE -ne $Expected) { throw "Helper returned $LASTEXITCODE, expected $Expected. $output" }
}
function Prepare([string]$Old, [string]$Stage, [string]$Receipt) {
    Invoke-Helper @('-Operation','prepare','-Source',$Old,'-Target',$Stage,'-Receipt',$Receipt,'-Backup',($Old+'-backup'))
}
function Commit([string]$Old, [string]$Stage, [string]$Receipt) {
    $backup = $Old + '-backup'
    [IO.Directory]::Move($Old, $backup)
    Invoke-Helper @('-Operation','move','-Source',$backup,'-Target',$Stage,'-Receipt',$Receipt)
    [IO.Directory]::Move($Stage, $Old)
    Invoke-Helper @('-Operation','cleanup','-Source',$backup,'-Target',$Old,'-Receipt',$Receipt)
    return $backup
}
function Test-InstallerTransaction {
    if (!$windows -or $PSVersionTable.PSVersion.Major -lt 7) { throw 'The optional NSIS fixture requires PowerShell 7 on a disposable Windows user.' }
    $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\ClaudeCage'
    $desktop = Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'Super Cage.lnk'
    $menu = Join-Path ([Environment]::GetFolderPath('Programs')) 'Super Cage'
    # The installer also removes the shortcuts named before the Super Cage rename.
    $legacy = @((Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'Cage.lnk'), (Join-Path ([Environment]::GetFolderPath('Programs')) 'Cage'))
    if ((Test-Path $key) -or (Test-Path -LiteralPath $desktop) -or (Test-Path -LiteralPath $menu) -or @($legacy | Where-Object { Test-Path -LiteralPath $_ }).Count) { throw 'The NSIS fixture refuses an existing Super Cage registration or shortcuts.' }
    $runtime = $false
    foreach ($hive in @([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryHive]::CurrentUser)) {
        $base = [Microsoft.Win32.RegistryKey]::OpenBaseKey($hive, [Microsoft.Win32.RegistryView]::Registry32)
        $client = $base.OpenSubKey('SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}')
        try { if ($client -and [string]$client.GetValue('pv') -notin @('','0.0.0.0')) { $runtime = $true } }
        finally { if ($client) { $client.Dispose() }; $base.Dispose() }
    }
    if (!$runtime) { Write-Output 'SKIP: quick NSIS transaction needs an existing WebView2 runtime; full installer acceptance is still required.'; return }
    $scenario = Join-Path $root 'nsis-transaction'; $app = Join-Path $scenario 'payload'; $target = Join-Path $scenario 'empty target'
    $setup = Join-Path $scenario 'fixture-setup.exe'
    $reportBase = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { [IO.Path]::GetTempPath() }
    $report = Join-Path $reportBase ('cage-smoke-installation-fixture-' + [guid]::NewGuid().ToString('N') + '.json')
    Write-File (Join-Path $app 'LICENSE.txt') 'Compile-only text payload; no Cage application or VM.'
    # Stands in for the installed program while the installer asks it to leave.
    [IO.Directory]::CreateDirectory((Join-Path $app 'resources')) | Out-Null
    & (Join-Path $env:SystemRoot 'Microsoft.NET\Framework64\v4.0.30319\csc.exe') /nologo /target:exe "/out:$app\resources\cage.exe" (Join-Path $PSScriptRoot 'windows-stop-fixture.cs') | Out-Host
    if ($LASTEXITCODE -ne 0) { throw 'The fixture program did not compile.' }
    $stopState = Join-Path $scenario 'stop-state'
    [IO.Directory]::CreateDirectory($stopState) | Out-Null
    App $app 'fixture'
    $version = (Get-Content (Join-Path $PSScriptRoot '../VERSION') -Raw).Trim()
    & (Get-Command makensis.exe -ErrorAction Stop).Source /V2 /INPUTCHARSET UTF8 "/DAPP_DIR=$app" "/DVERSION=$version" "/DVERSION_NUMERIC=$(($version -split '-')[0]).0" "/DFILE_MANIFEST=$app\Cage.install-files.json" "/DOUTPUT_FILE=$setup" (Join-Path $PSScriptRoot '../packaging/windows/Cage.nsi')
    if ($LASTEXITCODE -ne 0) { throw 'The production NSIS fixture did not compile.' }
    function Run-Fixture([string]$Executable, [string[]]$Arguments, [int]$Expected = 0, [int]$Seconds = 30) {
        $process = Start-Process -FilePath $Executable -ArgumentList $Arguments -PassThru
        try {
            if (!$process.WaitForExit($Seconds * 1000)) { $process.Kill($true); $process.WaitForExit(); throw "The owned NSIS fixture exceeded $Seconds seconds." }
            if ($process.ExitCode -ne $Expected) {
                foreach ($path in @($report, "$report.helper.json", "$report.uninstall.json", "$report.uninstall.json.helper.json")) {
                    if ((Test-Path -LiteralPath $path) -and (Get-Item -LiteralPath $path).Length -le 8192) { Write-Output ('Quick NSIS diagnostic: ' + (Get-Content -LiteralPath $path -Raw)) }
                }
                throw "The NSIS fixture returned $($process.ExitCode)."
            }
        } finally { $process.Dispose() }
    }
    function Start-Controller([string]$Answer) {
        Get-ChildItem -LiteralPath $stopState -File | Remove-Item
        Write-File (Join-Path $stopState 'answer') $Answer
        $process = Start-Process -FilePath (Join-Path $target 'resources/cage.exe') -ArgumentList 'serve' -WorkingDirectory $stopState -WindowStyle Hidden -PassThru
        $null = $process.Handle
        for ($i = 0; $i -lt 200 -and !(Test-Path -LiteralPath (Join-Path $stopState 'serving')); $i++) { Start-Sleep -Milliseconds 50 }
        Check (Test-Path -LiteralPath (Join-Path $stopState 'serving')) 'The fixture controller did not start.'
        return $process
    }
    $update = @('/S','/UPDATE','/DESKTOPSHORTCUT=0','/STARTMENUSHORTCUT=0',"/DIAGNOSTICS=`"$report`"","/D=$target")
    $savedStop = @{CLAUDE_CAGE_CONFIG = $env:CLAUDE_CAGE_CONFIG; CAGE_STOP_FIXTURE = $env:CAGE_STOP_FIXTURE}
    $env:CLAUDE_CAGE_CONFIG = Join-Path $scenario 'stop-profile/config.json'
    $env:CAGE_STOP_FIXTURE = $stopState
    $controller = $null
    try {
        [IO.Directory]::CreateDirectory($target) | Out-Null
        Run-Fixture $setup @('/S','/DESKTOPSHORTCUT=0','/STARTMENUSHORTCUT=0',"/DIAGNOSTICS=`"$report`"","/D=$target")
        Check ((Get-Content (Join-Path $target 'program.txt') -Raw) -eq 'fixture') 'NSIS did not publish its text payload.'
        Check (!(Test-Path -LiteralPath ($target + '.cage-installation.json'))) 'NSIS left the first-install receipt unfinished.'
        Check ((Get-ItemProperty $key).InstallLocation -eq $target) 'NSIS registered a different fixture target.'
        # Quitting Super Cage keeps its controller. An idle one leaves when the
        # installer asks, so the update is not refused.
        $controller = Start-Controller '{"status":"prepared"}'
        Run-Fixture $setup $update -Seconds 120
        Check ($controller.HasExited) 'The update replaced a running controller.'
        Check ((Get-Content -LiteralPath (Join-Path $stopState 'handoffs') -Raw).Trim() -eq ('prepare-update --json|' + $env:CLAUDE_CAGE_CONFIG)) 'The installer did not use the plain update handoff exactly once.'
        # A controller with work refuses, and so does the silent installer.
        $controller = Start-Controller '{"status":"stop_required","message":"busy"}'
        Run-Fixture $setup $update 2 -Seconds 120
        Check (!$controller.HasExited) 'The installer ended a controller that has work.'
        Check ((Get-Content -LiteralPath $report -Raw | ConvertFrom-Json).helperExit -eq 'application_environment_running') 'The installer did not name the running environment as its reason.'
        Write-File (Join-Path $stopState 'stop') ''
        Check ($controller.WaitForExit(10000)) 'The fixture controller did not stop.'
        # Nothing is ended without a person's answer, not even an orphan.
        $controller = Start-Controller '{"status":"prepared"}'
        Write-File (Join-Path $stopState 'linger') ''
        Run-Fixture $setup $update 2 -Seconds 120
        Check (!$controller.HasExited) 'The silent installer ended a remaining process.'
        Check ((Get-Content -LiteralPath $report -Raw | ConvertFrom-Json).helperExit -eq 'application_file_in_use') 'The installer did not report the remaining process.'
        Remove-Item -LiteralPath (Join-Path $stopState 'linger')
        Check ($controller.WaitForExit(10000)) 'The fixture controller did not stop.'
        # A read-only program file is not a running application.
        $locked = Join-Path $target 'resources/cage.exe'
        Set-ItemProperty -LiteralPath $locked -Name IsReadOnly -Value $true
        try { Run-Fixture $setup $update 2 -Seconds 120 } finally { Set-ItemProperty -LiteralPath $locked -Name IsReadOnly -Value $false }
        Check ((Get-Content -LiteralPath $report -Raw | ConvertFrom-Json).helperExit -eq 'application_file_unwritable') 'A read-only program file was reported as a running application.'
        Check (!(Test-Path -LiteralPath ($target + '.cage-installation.json'))) 'A refused update left a transaction receipt.'
        # The uninstaller below has to ask in the same way.
        $controller = Start-Controller '{"status":"prepared"}'
    } finally {
        if (Test-Path $key) {
            if ((Get-ItemProperty $key).InstallLocation -ne $target) { throw 'NSIS fixture registration changed owner; retained for inspection.' }
            Run-Fixture (Join-Path $target 'Uninstall.exe') @('/S',('/DIAGNOSTICS="' + $report + '.uninstall.json"'))
            # NSIS can return from its bootstrapper while the TEMP worker is
            # still running. Its helper removes the target before NSIS clears
            # registration and shortcuts, so target disappearance is not done.
            $deadline = [DateTime]::UtcNow.AddSeconds(120)
            while (((Test-Path -LiteralPath $target) -or (Test-Path $key) -or (Test-Path -LiteralPath $desktop) -or (Test-Path -LiteralPath $menu)) -and [DateTime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 100 }
        }
        if ($controller -and !$controller.HasExited) { $controller.Kill(); $controller.WaitForExit() }
        foreach ($name in $savedStop.Keys) { [Environment]::SetEnvironmentVariable($name, $savedStop[$name]) }
    }
    $remaining = @{target = (Test-Path -LiteralPath $target); registration = (Test-Path $key); desktopShortcut = (Test-Path -LiteralPath $desktop); startMenu = (Test-Path -LiteralPath $menu)}
    if ($remaining.Values -contains $true) {
        foreach ($path in @("$report.uninstall.json", "$report.uninstall.json.helper.json")) {
            if ((Test-Path -LiteralPath $path) -and (Get-Item -LiteralPath $path).Length -le 8192) { Write-Output ('Quick NSIS uninstall diagnostic: ' + (Get-Content -LiteralPath $path -Raw)) }
        }
    }
    Check (!($remaining.Values -contains $true)) ('NSIS fixture did not finish uninstalling owned artifacts: ' + ($remaining | ConvertTo-Json -Compress))
    # A Super Cage folder cleaned by hand keeps CageData but has lost its
    # identity file. The installer reuses it and keeps every remaining file.
    $leftover = Join-Path $scenario 'leftover target'
    Write-File (Join-Path $leftover 'CageData/vm/disk.vhdx') 'persistent disk'
    Write-File (Join-Path $leftover 'notes.txt') 'personal notes'
    # A failed reuse rolls back and finishes its receipt, so a rerun can start.
    $held = [IO.File]::Open((Join-Path $leftover 'notes.txt'), 'Open', 'Read', 'Read')
    try { Run-Fixture $setup @('/S','/DESKTOPSHORTCUT=0','/STARTMENUSHORTCUT=0',"/DIAGNOSTICS=`"$report`"","/D=$leftover") 2 } finally { $held.Dispose() }
    Check (!(Test-Path -LiteralPath ($leftover + '.cage-installation.json'))) 'A failed reuse left its receipt and blocks the next installation.'
    Check ((Get-Content (Join-Path $leftover 'notes.txt') -Raw) -eq 'personal notes') 'A failed reuse moved or lost a personal file.'
    Check ((Get-Content (Join-Path $leftover 'CageData/vm/disk.vhdx') -Raw) -eq 'persistent disk') 'A failed reuse changed CageData.'
    Check (!(Test-Path $key) -and !(Test-Path -LiteralPath (Join-Path $leftover 'program.txt'))) 'A failed reuse published or registered the program.'
    try {
        Run-Fixture $setup @('/S','/DESKTOPSHORTCUT=0','/STARTMENUSHORTCUT=0',"/DIAGNOSTICS=`"$report`"","/D=$leftover")
        Check ((Get-Content (Join-Path $leftover 'program.txt') -Raw) -eq 'fixture') 'NSIS refused a Super Cage folder without its identity file.'
        Check ((Get-Content (Join-Path $leftover 'CageData/vm/disk.vhdx') -Raw) -eq 'persistent disk') 'Reusing a Super Cage folder changed CageData.'
        Check ((Get-Content (Join-Path $leftover 'notes.txt') -Raw) -eq 'personal notes') 'Reusing a Super Cage folder moved or lost a personal file.'
        Check ((Get-Content (Join-Path $leftover 'Cage.install-id') -Raw) -eq 'io.github.lee-xeo.claude-cage') 'The reused folder has no identity file.'
        Check (!(Test-Path -LiteralPath ($leftover + '.cage-installation.json'))) 'NSIS left the reuse receipt unfinished.'
        Check ((Get-ItemProperty $key).InstallLocation -eq $leftover) 'NSIS registered a different reused target.'
    } finally {
        if ((Test-Path $key) -and (Get-ItemProperty $key).InstallLocation -eq $leftover) {
            Run-Fixture (Join-Path $leftover 'Uninstall.exe') @('/S',('/DIAGNOSTICS="' + $report + '.uninstall.json"'))
            $deadline = [DateTime]::UtcNow.AddSeconds(120)
            while (((Test-Path -LiteralPath (Join-Path $leftover 'Uninstall.exe')) -or (Test-Path $key)) -and [DateTime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 100 }
        }
    }
    Check (!(Test-Path $key) -and !(Test-Path -LiteralPath (Join-Path $leftover 'program.txt'))) 'Uninstalling the reused folder left the program or its registration.'
    Check ((Get-Content (Join-Path $leftover 'CageData/vm/disk.vhdx') -Raw) -eq 'persistent disk') 'Uninstalling the reused folder changed CageData.'
    # Another program's files still stop the installation before any change.
    $foreign = Join-Path $scenario 'foreign target'
    Write-File (Join-Path $foreign 'notes.txt') 'another program'
    Run-Fixture $setup @('/S','/DESKTOPSHORTCUT=0','/STARTMENUSHORTCUT=0',"/DIAGNOSTICS=`"$report`"","/D=$foreign") 2
    Check ((@(Get-ChildItem -LiteralPath $foreign -Force).Name -join ',') -eq 'notes.txt') 'NSIS changed a folder of another program.'
    Check (!(Test-Path $key)) 'NSIS registered a folder of another program.'
    Write-Output 'PASS: production NSIS silently installed/uninstalled its text-only fixture through PowerShell 5.1 transactions; no application or VM was started.'
}
try {
    if ($InstallerSmoke) { Test-InstallerTransaction }
    # A new install has no backup path or existing ownership manifest.
    $scenario = Join-Path $root 'first-install'
    $old = Join-Path $scenario 'empty-destination'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
    [IO.Directory]::CreateDirectory($old) | Out-Null
    App $stage 'fresh'
    Invoke-Helper @('-Operation','prepare','-Source',$old,'-Target',$stage,'-Receipt',$receipt)
    $transfer = Get-Content -LiteralPath $receipt -Raw | ConvertFrom-Json
    Check (!$transfer.backupPath -and @($transfer.moves).Count -eq 0) 'First install invented a backup or personal file transfer.'
    [IO.Directory]::Delete($old); [IO.Directory]::Move($stage, $old)
    Invoke-Helper @('-Operation','complete','-Target',$old,'-Receipt',$receipt) -WithoutFileHash
    Check (!(Test-Path -LiteralPath $receipt)) 'First install did not finish its transaction.'

    $diagnostic = Join-Path $scenario 'diagnostic.json'
    Write-File (Join-Path $old 'Cage.install-files.json') 'invalid-private-manifest'
    Invoke-Helper @('-Operation','prepare','-Target',$old,'-Receipt',$receipt,'-Diagnostics',$diagnostic) 1
    $text = Get-Content -LiteralPath $diagnostic -Raw
    $failure = $text | ConvertFrom-Json
    Check ($failure.operation -eq 'prepare' -and $failure.phase -eq 'reading_new_manifest' -and @($failure.errors).Count -gt 0) 'Helper omitted its safe failure classification.'
    Check (!$text.Contains($root) -and !$text.Contains('invalid-private-manifest') -and !$text.Contains('message')) 'Helper diagnostic contains file paths or private error text.'

    foreach ($manifestState in @('current','missing','invalid')) {
        $scenario = Join-Path $root $manifestState
        $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
        App $old 'old'; App $stage 'new'
        $manifest = Join-Path $old 'Cage.install-files.json'
        if ($manifestState -eq 'missing') { Remove-Item $manifest }
        if ($manifestState -eq 'invalid') { Write-File $manifest '{broken' }
        Write-File (Join-Path $old 'my-project/work.txt') 'project data'
        Write-File (Join-Path $old 'resources/customizable.txt') 'user customization'
        Write-File (Join-Path $scenario 'outside/config.txt') 'outside data'
        [IO.Directory]::CreateDirectory((Join-Path $old 'empty-project')) | Out-Null
        foreach ($file in @('state/guest-media/system.img','state/lima/instance/disk','cache/lima/image')) {
            Write-File (Join-Path $old ('CageData/' + $file)) ('persistent-' + $file)
        }
        Prepare $old $stage $receipt
        Check ((Get-Content (Join-Path $old 'program.txt') -Raw) -eq 'old') 'Preparation modified the original installation.'
        $backup = Commit $old $stage $receipt
        Check ((Get-Content (Join-Path $old 'program.txt') -Raw) -eq 'new') 'New program was overwritten by legacy files.'
        Check ((Get-Content (Join-Path $old 'my-project/work.txt') -Raw) -eq 'project data') 'Project data was lost.'
        Check ((Get-Content (Join-Path $scenario 'outside/config.txt') -Raw) -eq 'outside data') 'External profile was modified.'
        Check (Test-Path (Join-Path $old 'empty-project') -PathType Container) 'Empty project directory was lost.'
        $copies = @(Get-ChildItem (Join-Path $old 'Cage-preserved-files') -File -Recurse | Where-Object { (Get-Content $_.FullName -Raw) -eq 'user customization' })
        Check ($copies.Count -eq 1) 'Modified same-name program content was not retained exactly once.'
        Check (!(Test-Path $backup)) 'Completed transfer left a full old application copy.'
        foreach ($file in @('state/guest-media/system.img','state/lima/instance/disk','cache/lima/image')) {
            Check ((Get-Content (Join-Path $old ('CageData/' + $file)) -Raw) -eq ('persistent-' + $file)) 'Update changed CageData.'
        }
        $embedded = Join-Path $scenario 'embedded.json'
        Copy-Item (Join-Path $old 'Cage.install-files.json') $embedded
        Write-File (Join-Path $old 'resources/customizable.txt') 'new customization'
        Invoke-Helper @('-Operation','uninstall','-Target',$old,'-Manifest',$embedded)
        Check (!(Test-Path (Join-Path $old 'program.txt'))) 'Uninstaller retained an unchanged program file.'
        Check ((Get-Content (Join-Path $old 'my-project/work.txt') -Raw) -eq 'project data') 'Uninstall deleted a project.'
        Check ((Get-Content (Join-Path $old 'resources/customizable.txt') -Raw) -eq 'new customization') 'Uninstall deleted a modified program file.'
        Check (Test-Path (Join-Path $old 'empty-project') -PathType Container) 'Uninstall deleted an unknown empty project.'
        Check (Test-Path (Join-Path $old 'Cage.install-id')) 'Retained data directory cannot be recognized on reinstall.'
        foreach ($file in @('state/guest-media/system.img','state/lima/instance/disk','cache/lima/image')) {
            Check ((Get-Content (Join-Path $old ('CageData/' + $file)) -Raw) -eq ('persistent-' + $file)) 'Uninstall changed CageData.'
        }
        App $stage 'reinstalled'
        Prepare $old $stage $receipt
        $null = Commit $old $stage $receipt
        Check ((Get-Content (Join-Path $old 'my-project/work.txt') -Raw) -eq 'project data') 'Reinstall after uninstall lost the project.'
        foreach ($file in @('state/guest-media/system.img','state/lima/instance/disk','cache/lima/image')) {
            Check ((Get-Content (Join-Path $old ('CageData/' + $file)) -Raw) -eq ('persistent-' + $file)) 'Reinstall changed CageData.'
        }
    }
    $scenario = Join-Path $root 'concurrent'
    $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
    App $old 'old'; App $stage 'new'
    Write-File (Join-Path $old 'project.txt') 'first'
    Prepare $old $stage $receipt
    Write-File (Join-Path $old 'project.txt') 'late edit'
    Write-File (Join-Path $old 'new-project.txt') 'created during install'
    [IO.Directory]::CreateDirectory((Join-Path $old 'late-empty-project')) | Out-Null
    $null = Commit $old $stage $receipt
    $late = @(Get-ChildItem (Join-Path $old 'Cage-preserved-files') -File -Recurse)
    Check ((Get-Content (Join-Path $old 'project.txt') -Raw) -eq 'late edit') 'Concurrent edit was deleted.'
    Check (@($late | Where-Object { (Get-Content $_.FullName -Raw) -eq 'created during install' }).Count -eq 1) 'Concurrent new file was deleted.'
    Check (@(Get-ChildItem (Join-Path $old 'Cage-preserved-files') -Directory -Recurse | Where-Object Name -eq 'late-empty-project').Count -eq 1) 'Concurrent empty project was deleted.'
    $scenario = Join-Path $root 'rollback'
    $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
    App $old 'old'; App $stage 'new'
    Write-File (Join-Path $old 'project.txt') 'rollback project'
    Write-File (Join-Path $old 'CageData/state/lima/disk') 'rollback disk'
    Prepare $old $stage $receipt
    $backup = $old + '-backup'
    [IO.Directory]::Move($old, $backup)
    Remove-Item -LiteralPath $stage -Recurse
    try { [IO.Directory]::Move($stage, $old); throw 'Expected the missing stage to fail.' }
    catch [IO.DirectoryNotFoundException] { [IO.Directory]::Move($backup, $old) }
    Invoke-Helper @('-Operation','complete','-Target',$old,'-Receipt',$receipt)
    Check ((Get-Content (Join-Path $old 'project.txt') -Raw) -eq 'rollback project') 'Failed replacement lost the original project.'
    Check ((Get-Content (Join-Path $old 'program.txt') -Raw) -eq 'old') 'Failed replacement changed the original program.'
    Check ((Get-Content (Join-Path $old 'CageData/state/lima/disk') -Raw) -eq 'rollback disk') 'Failed replacement changed CageData.'
    $stage = Join-Path $scenario 'staged-again'; App $stage 'new'
    $locked = [IO.File]::Open((Join-Path $old 'program.txt'), 'Open', 'ReadWrite', 'None')
    try { Invoke-Helper @('-Operation','prepare','-Source',$old,'-Target',$stage,'-Receipt',$receipt) 1 }
    finally { $locked.Dispose() }
    Check ((Get-Content (Join-Path $old 'project.txt') -Raw) -eq 'rollback project') 'Failed preparation changed a locked project.'
    $fresh = Join-Path $root 'fresh'; App $fresh 'fresh'
    $embedded = Join-Path $root 'fresh-embedded.json'; Copy-Item (Join-Path $fresh 'Cage.install-files.json') $embedded
    Invoke-Helper @('-Operation','uninstall','-Target',$fresh,'-Manifest',$embedded)
    Check (!(Test-Path $fresh)) 'An unmodified installation was not fully removed.'
    $scenario = Join-Path $root 'links'
    $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
    App $old 'old'; App $stage 'new'
    Write-File (Join-Path $scenario 'outside/target.txt') 'external link target'
    [IO.Directory]::CreateDirectory((Join-Path $old 'my-project')) | Out-Null
    New-FileLink (Join-Path $old 'my-project/relative.txt') '../../outside/target.txt'
    New-FileLink (Join-Path $old 'my-project/missing.txt') 'missing-target'
    $junction = Join-Path $old 'my-project/junction'
    if ($windows) {
        & cmd.exe /c mklink /J $junction (Join-Path $scenario 'outside') | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the isolated junction fixture.' }
    } else { [IO.Directory]::CreateSymbolicLink($junction, (Join-Path $scenario 'outside')) | Out-Null }
    Prepare $old $stage $receipt
    $null = Commit $old $stage $receipt
    Check ((Read-Link (Join-Path $old 'my-project/relative.txt')) -eq '../../outside/target.txt') 'Relative symlink text changed during installation.'
    Check ((Get-Content (Join-Path $old 'my-project/relative.txt') -Raw) -eq 'external link target') 'Relative symlink no longer reaches its target.'
    Check ((Read-Link (Join-Path $old 'my-project/missing.txt')) -eq 'missing-target') 'Dangling symlink was lost.'
    Check ((Get-Content (Join-Path $junction 'target.txt') -Raw) -eq 'external link target') 'Directory link was not retained.'
    $embedded = Join-Path $scenario 'embedded.json'; Copy-Item (Join-Path $old 'Cage.install-files.json') $embedded
    Invoke-Helper @('-Operation','uninstall','-Target',$old,'-Manifest',$embedded)
    Check ((Get-Content (Join-Path $scenario 'outside/target.txt') -Raw) -eq 'external link target') 'Uninstall changed an external link target.'
    Check ((Read-Link (Join-Path $old 'my-project/relative.txt')) -eq '../../outside/target.txt') 'Uninstall removed a project link.'
    $scenario = Join-Path $root 'linked-program-directory'
    $old = Join-Path $scenario 'installed'; App $old 'old'
    $embedded = Join-Path $scenario 'embedded.json'; Copy-Item (Join-Path $old 'Cage.install-files.json') $embedded
    Write-File (Join-Path $scenario 'outside/customizable.txt') 'default-old'
    Remove-Item (Join-Path $old 'resources') -Recurse
    if ($windows) {
        & cmd.exe /c mklink /J (Join-Path $old 'resources') (Join-Path $scenario 'outside') | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the isolated junction fixture.' }
    } else { [IO.Directory]::CreateSymbolicLink((Join-Path $old 'resources'), (Join-Path $scenario 'outside')) | Out-Null }
    Invoke-Helper @('-Operation','uninstall','-Target',$old,'-Manifest',$embedded)
    Check ((Get-Content (Join-Path $scenario 'outside/customizable.txt') -Raw) -eq 'default-old') 'Uninstall followed a replaced program directory link.'
    Check ([bool]((Get-Item (Join-Path $old 'resources') -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) 'Uninstall removed a user directory link.'
    $scenario = Join-Path $root 'linked-installation-root'
    $actual = Join-Path $scenario 'actual'; $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
    App $actual 'old'; App $stage 'new'
    Write-File (Join-Path $actual 'my-project/work.txt') 'external installation project'
    if ($windows) {
        & cmd.exe /c mklink /J $old $actual | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the isolated installation junction.' }
    } else { [IO.Directory]::CreateSymbolicLink($old, $actual) | Out-Null }
    Invoke-Helper @('-Operation','prepare','-Source',$old,'-Target',$stage,'-Receipt',$receipt) 1
    Check ((Get-Content (Join-Path $actual 'my-project/work.txt') -Raw) -eq 'external installation project') 'Preparation followed the installation root link and changed its target.'
    Check (!(Test-Path $receipt)) 'Preparation published a transaction for a redirected installation root.'
    $scenario = Join-Path $root 'move-rollback'
    $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
    App $old 'old'; App $stage 'new'
    Write-File (Join-Path $old 'first-project/work.txt') 'first user project'
    Write-File (Join-Path $old 'second-project/work.txt') 'second user project'
    New-FileLink (Join-Path $old 'first-project/link.txt') 'work.txt'
    Prepare $old $stage $receipt
    $moves = @((Get-Content $receipt -Raw | ConvertFrom-Json).moves)
    $backup = $old + '-backup'; [IO.Directory]::Move($old, $backup)
    [IO.Directory]::CreateDirectory((Join-Path $stage $moves[-1].destination)) | Out-Null
    Invoke-Helper @('-Operation','move','-Source',$backup,'-Target',$stage,'-Receipt',$receipt) 1
    Invoke-Helper @('-Operation','restore','-Source',$stage,'-Target',$backup,'-Receipt',$receipt)
    [IO.Directory]::Move($backup, $old)
    Check ((Get-Content (Join-Path $old 'first-project/work.txt') -Raw) -eq 'first user project') 'Rollback missed an already moved project.'
    Check ((Get-Content (Join-Path $old 'second-project/work.txt') -Raw) -eq 'second user project') 'Rollback changed the project whose move failed.'
    Check ((Read-Link (Join-Path $old 'first-project/link.txt')) -eq 'work.txt') 'Rollback changed a relative project link.'
    $scenario = Join-Path $root 'type-conflicts'
    $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
    App $old 'old'; App $stage 'new'
    Remove-Item (Join-Path $old 'Cage.install-files.json')
    Write-File (Join-Path $old 'obsolete.dll') 'obsolete library'
    Write-File (Join-Path $old 'resources/new-tool/data.txt') 'user directory'
    Write-File (Join-Path $stage 'resources/new-tool') 'new program file'
    Prepare $old $stage $receipt
    $null = Commit $old $stage $receipt
    Check (!(Test-Path (Join-Path $old 'obsolete.dll'))) 'Legacy unknown DLL remained in the new application loader path.'
    Check ((Get-Content (Join-Path $old 'resources/new-tool') -Raw) -eq 'new program file') 'A user directory replaced a new program file.'
    $retained = @(Get-ChildItem (Join-Path $old 'Cage-preserved-files') -File -Recurse)
    Check (@($retained | Where-Object { (Get-Content $_.FullName -Raw) -eq 'obsolete library' }).Count -eq 1) 'Legacy DLL bytes were lost.'
    Check (@($retained | Where-Object { (Get-Content $_.FullName -Raw) -eq 'user directory' }).Count -eq 1) 'Conflicting user directory was lost.'
    # Packaged Windows installations keep their default storage in CageData.
    # A registered VM may hold its disk open; the update must neither move
    # nor wait for it, and the installation folder itself stays (#108).
    $scenario = Join-Path $root 'kept-data'
    $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
    $backup = $old + '-backup'
    App $old 'old'; App $stage 'new'
    Write-File (Join-Path $old 'CageData/vm/disk.vhdx') 'persistent disk'
    Write-File (Join-Path $old 'my-project/work.txt') 'kept project'
    $disk = [IO.File]::Open((Join-Path $old 'CageData/vm/disk.vhdx'), 'Open', 'Read', 'Read')
    try {
        Invoke-Helper @('-Operation','prepare','-Source',$old,'-Target',$stage,'-Receipt',$receipt,'-Backup',$backup,'-KeepInPlace','CageData')
        Check (!(@((Get-Content $receipt -Raw | ConvertFrom-Json).moves) | Where-Object { $_.path -like 'CageData*' })) 'Preparation scheduled the kept data folder for a move.'
        Invoke-Helper @('-Operation','detach','-Source',$old,'-Target',$backup,'-Receipt',$receipt)
        Check ((@(Get-ChildItem -LiteralPath $old -Force).Name -join ',') -eq 'CageData') 'Detaching left program entries or moved the kept data folder.'
        Invoke-Helper @('-Operation','move','-Source',$backup,'-Target',$stage,'-Receipt',$receipt)
        Invoke-Helper @('-Operation','attach','-Source',$stage,'-Target',$old,'-Receipt',$receipt)
        Check (!(Test-Path -LiteralPath $stage)) 'Attaching left the staged folder behind.'
        Invoke-Helper @('-Operation','cleanup','-Source',$backup,'-Target',$old,'-Receipt',$receipt)
    } finally { $disk.Dispose() }
    Check ((Get-Content (Join-Path $old 'program.txt') -Raw) -eq 'new') 'The kept-data update did not publish the new program.'
    Check ((Get-Content (Join-Path $old 'CageData/vm/disk.vhdx') -Raw) -eq 'persistent disk') 'The kept data changed.'
    Check ((Get-Content (Join-Path $old 'my-project/work.txt') -Raw) -eq 'kept project') 'The kept-data update lost a project.'
    Check (!(Test-Path -LiteralPath $backup) -and !(Test-Path -LiteralPath $receipt)) 'The kept-data update left its backup or receipt.'
    if ($windows) {
        # An open program file blocks detaching; every moved entry returns and
        # the diagnostic names only the kind of entry, never its path.
        $scenario = Join-Path $root 'detach-rollback'
        $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'staged'; $receipt = Join-Path $scenario 'receipt.json'
        $backup = $old + '-backup'; $diagnostic = Join-Path $scenario 'detach.json'
        App $old 'old'; App $stage 'new'
        Write-File (Join-Path $old 'CageData/vm/disk.vhdx') 'persistent disk'
        Write-File (Join-Path $old 'my-project/work.txt') 'kept project'
        $before = @(Get-ChildItem -LiteralPath $old -Force).Name -join ','
        Invoke-Helper @('-Operation','prepare','-Source',$old,'-Target',$stage,'-Receipt',$receipt,'-Backup',$backup,'-KeepInPlace','CageData')
        $held = [IO.File]::Open((Join-Path $old 'program.txt'), 'Open', 'Read', 'Read')
        try { Invoke-Helper @('-Operation','detach','-Source',$old,'-Target',$backup,'-Receipt',$receipt,'-Diagnostics',$diagnostic) 1 }
        finally { $held.Dispose() }
        Check ((@(Get-ChildItem -LiteralPath $old -Force).Name -join ',') -eq $before) 'A failed detach did not return every moved entry.'
        Check (!(Test-Path -LiteralPath $backup)) 'A failed detach left an empty backup folder.'
        $text = Get-Content -LiteralPath $diagnostic -Raw
        $failure = $text | ConvertFrom-Json
        Check ($failure.operation -eq 'detach' -and $failure.blocked -eq 'program') 'The detach diagnostic did not classify the blocking entry.'
        Check (!$text.Contains($root) -and !$text.Contains('program.txt')) 'The detach diagnostic contains file paths.'
        Invoke-Helper @('-Operation','complete','-Target',$old,'-Receipt',$receipt)
        Check (!(Test-Path -LiteralPath $receipt)) 'Completing a failed detach left its receipt.'
    }
    $scenario = Join-Path $root 'legacy-automatic-rollback'
    $old = Join-Path $scenario 'installed'; $stage = Join-Path $scenario 'restored'; $receipt = Join-Path $scenario 'receipt.json'
    App $stage 'old-program'
    Remove-Item (Join-Path $stage 'Cage.install-files.json')
    Write-File (Join-Path $stage 'my-project/work.txt') 'before attempted update'
    Write-File (Join-Path $stage 'personal.txt') 'old personal file'
    App $old 'failed-new-program'
    Write-File (Join-Path $old 'my-project/work.txt') 'saved while the new version was running'
    Write-File (Join-Path $old 'personal.txt') 'latest personal file'
    New-FileLink (Join-Path $old 'my-project/latest-link.txt') 'work.txt'
    Invoke-Helper @('-Operation','prepare','-Source',$old,'-Target',$stage,'-Receipt',$receipt,'-Backup',($old+'-backup'),'-LegacyTarget')
    $null = Commit $old $stage $receipt
    Check ((Get-Content (Join-Path $old 'program.txt') -Raw) -eq 'old-program') 'Legacy recovery did not restore the previous program.'
    Check ((Get-Content (Join-Path $old 'my-project/work.txt') -Raw) -eq 'saved while the new version was running') 'Legacy recovery put an old project at the active path.'
    Check ((Get-Content (Join-Path $old 'personal.txt') -Raw) -eq 'latest personal file') 'Legacy recovery put an old personal file at the active path.'
    Check ((Read-Link (Join-Path $old 'my-project/latest-link.txt')) -eq 'work.txt') 'Legacy recovery lost the current relative link.'
    $previousCopies = @(Get-ChildItem (Join-Path $old 'Cage-preserved-files') -File -Recurse)
    Check (@($previousCopies | Where-Object { (Get-Content $_.FullName -Raw) -eq 'before attempted update' }).Count -eq 1) 'Legacy recovery deleted the previous project version.'
    Check (@($previousCopies | Where-Object { (Get-Content $_.FullName -Raw) -eq 'old personal file' }).Count -eq 1) 'Legacy recovery deleted the previous personal-file version.'
    if ($windows) {
        & $HelperShell -NoProfile -File (Join-Path $PSScriptRoot 'test-windows-verified-file-deletion.ps1')
        if ($LASTEXITCODE -ne 0) { throw 'Verified-handle deletion regression failed.' }
    }
    Write-Output "Installation file ownership: $checks checks passed."
} finally {
    if (Test-Path -LiteralPath $root) { Remove-TestTree $root; [IO.Directory]::Delete($root) }
}
