#requires -Version 7.0
[CmdletBinding()]
param(
    [switch]$NoShortcut,
    [switch]$SkipUI,
    [switch]$BuildOnly,
    [string]$FromBuild,
    [string]$GoPath
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$repo = Split-Path $PSScriptRoot -Parent
$project = Join-Path $repo 'desktop/windows-wsl'
$stage = Join-Path $repo ('_output/windows-wsl/' + [guid]::NewGuid().ToString('N'))
$gatewayName = 'cage-windows-amd64.exe'
$localAppData = [Environment]::GetFolderPath('LocalApplicationData')
if ([string]::IsNullOrWhiteSpace($localAppData)) { throw '无法定位当前用户的 LocalAppData。' }
$install = Join-Path $localAppData 'SuperCageWSL'
$exe = Join-Path $install 'cage-wsl.exe'
$gateway = Join-Path $install "resources/$gatewayName"
$nsis = Get-Command makensis.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
if (-not $nsis) {
    $nsis = @($env:ProgramFiles, ${env:ProgramFiles(x86)} | Where-Object { $_ } | ForEach-Object {
        Join-Path $_ 'NSIS/makensis.exe'
    } | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1) | Select-Object -First 1
}

function Set-CageWslShortcut([string]$Folder) {
    if ([string]::IsNullOrWhiteSpace($Folder)) { throw '无法定位快捷方式目录。' }
    $null = [IO.Directory]::CreateDirectory($Folder)
    $path = Join-Path $Folder 'Super Cage WSL Desktop.lnk'
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut($path)
    if ((Test-Path -LiteralPath $path) -and $link.TargetPath -ine $exe) {
        throw "已有快捷方式指向其他应用，请检查 $path"
    }
    $link.TargetPath = $exe
    $link.WorkingDirectory = $install
    $link.IconLocation = "$exe,0"
    $link.Description = 'Super Cage WSL 和 Agent指挥中心'
    $link.Save()
    return $path
}

function Publish-CageWslPackage {
    $resources = Join-Path $stage 'resources'
    $null = [IO.Directory]::CreateDirectory($resources)
    $go = if ($GoPath) { (Resolve-Path -LiteralPath $GoPath).Path } else {
        (Get-Command go.exe -CommandType Application -ErrorAction Stop).Source
    }
    $savedGo = @($env:GOOS, $env:GOARCH, $env:CGO_ENABLED, $env:GOTMPDIR)
    Push-Location -LiteralPath $repo
    try {
        if (-not $SkipUI) {
            if (-not (Test-Path -LiteralPath 'ui/node_modules')) {
                & npm.cmd --prefix ui ci --no-audit --no-fund
                if ($LASTEXITCODE -ne 0) { throw '前端依赖安装失败。' }
            }
            & npm.cmd --prefix ui run build
            if ($LASTEXITCODE -ne 0) { throw '前端构建失败。' }
        }
        & node ui/scripts/verify-build.mjs
        if ($LASTEXITCODE -ne 0) { throw '前端资源未通过校验。' }
        $env:GOOS, $env:GOARCH, $env:CGO_ENABLED = 'windows', 'amd64', '0'
        if (-not $env:GOTMPDIR) { $env:GOTMPDIR = (Join-Path $repo '_output') }
        & $go build -trimpath -o (Join-Path $resources $gatewayName) ./cmd/cage
        if ($LASTEXITCODE -ne 0) { throw 'Windows 网关构建失败。' }
    } finally {
        $env:GOOS, $env:GOARCH, $env:CGO_ENABLED, $env:GOTMPDIR = $savedGo
        Pop-Location
    }
    Push-Location -LiteralPath $project
    try {
        $publishArgs = @('publish', 'Cage.Wsl.csproj', '-c', 'Release', '-r', 'win-x64', '--self-contained', 'true',
            '-o', $stage, '--nologo', '-p:PublishSingleFile=true', '-p:IncludeNativeLibrariesForSelfExtract=true',
            '-p:EnableCompressionInSingleFile=true', '-p:DebugType=embedded', '-p:NuGetAudit=false')
        & dotnet @publishArgs
        if ($LASTEXITCODE -ne 0) { throw "WSL 桌面壳构建失败，退出码 $LASTEXITCODE。" }
    } finally {
        Pop-Location
    }
}

function Install-CageWslFile([string]$Source, [string]$Target) {
    $null = [IO.Directory]::CreateDirectory((Split-Path $Target -Parent))
    $hash = (Get-FileHash -LiteralPath $Source).Hash
    $backup = $null
    if (Test-Path -LiteralPath $Target -PathType Leaf) {
        $oldHash = (Get-FileHash -LiteralPath $Target).Hash
        if ($hash -eq $oldHash) { return @{ path = $Target; sha256 = $hash; backup = $null } }
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmssfff'
        $backup = Join-Path (Split-Path $Target -Parent) ([IO.Path]::GetFileNameWithoutExtension($Target) + ".bak-$stamp.exe")
        [IO.File]::Copy($Target, $backup)
        if ((Get-FileHash -LiteralPath $backup).Hash -ne $oldHash) { throw "备份校验失败：$Target" }
    }
    $candidate = $Target + '.' + [guid]::NewGuid().ToString('N') + '.stage'
    [IO.File]::Copy($Source, $candidate)
    if ((Get-FileHash -LiteralPath $candidate).Hash -ne $hash) { throw "候选文件校验失败：$Target" }
    [IO.File]::Move($candidate, $Target, $true)
    if ((Get-FileHash -LiteralPath $Target).Hash -ne $hash) { throw "发布文件校验失败：$Target" }
    return @{ path = $Target; sha256 = $hash; backup = $backup }
}

if ($FromBuild) {
    if ($BuildOnly) { throw '-FromBuild 用于安装，不能与 -BuildOnly 同用。' }
    $stage = (Resolve-Path -LiteralPath $FromBuild).Path
} else {
    Publish-CageWslPackage
}
$shellArtifact = Join-Path $stage 'cage-wsl.exe'
$gatewayArtifact = Join-Path $stage "resources/$gatewayName"
if (-not (Test-Path -LiteralPath $shellArtifact -PathType Leaf) -or -not (Test-Path -LiteralPath $gatewayArtifact -PathType Leaf)) {
    throw '发布包须同时包含 cage-wsl.exe 和 resources 下的 Windows 网关。'
}
if ($BuildOnly) {
    [ordered]@{ package = $stage; executable = $shellArtifact; gateway = $gatewayArtifact;
        gatewaySha256 = (Get-FileHash -LiteralPath $gatewayArtifact).Hash; nsisAvailable = [bool]$nsis } | ConvertTo-Json
    return
}
foreach ($target in @($exe, $gateway)) {
    if (Get-Process ([IO.Path]::GetFileNameWithoutExtension($target)) -ErrorAction SilentlyContinue | Where-Object Path -EQ $target) {
        if ($target -eq $exe) { throw '旧桌面壳正在运行。请从托盘菜单选择「退出」，然后重新安装。' }
        throw '随包 Windows 网关正在运行。请完成网关维护交接后重新安装。'
    }
}
$gatewayInstall = Install-CageWslFile $gatewayArtifact $gateway
$shellInstall = Install-CageWslFile $shellArtifact $exe
$desktop = $null
$startMenu = $null
if (-not $NoShortcut) {
    $desktop = Set-CageWslShortcut ([Environment]::GetFolderPath('DesktopDirectory'))
    $startMenu = Set-CageWslShortcut ([Environment]::GetFolderPath('Programs'))
}

[ordered]@{ package = $stage; executable = $exe; shell = $shellInstall; gateway = $gatewayInstall;
    desktopShortcut = $desktop; startMenuShortcut = $startMenu; nsisAvailable = [bool]$nsis } | ConvertTo-Json -Depth 4
