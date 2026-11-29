param(
    [ValidatePattern('^\d+\.\d+(\.\d+){0,2}$')]
    [string]$Version = '2.1',
    [string]$InnoCompiler
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
if (-not $InnoCompiler) {
    $candidates = @((Get-Command ISCC.exe -ErrorAction SilentlyContinue).Source)
    foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, "$env:LOCALAPPDATA\Programs")) {
        if ($base) {
            $candidates += Join-Path $base 'Inno Setup 6\ISCC.exe'
        }
    }
    $InnoCompiler = $candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } |
        Select-Object -First 1
}
if (-not $InnoCompiler) {
    throw 'Install Inno Setup 6.7 (https://jrsoftware.org/inno-setup/downloads) or specify -InnoCompiler.'
}
$InnoCompiler = (Resolve-Path -LiteralPath $InnoCompiler).Path
if (-not (Test-Path -LiteralPath (Join-Path $project '.packages\PyInstaller\__main__.py') -PathType Leaf)) {
    & (Join-Path $project 'setup.ps1') -Build
}

$buildRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$stage = Join-Path $buildRoot ('motorcan-installer-' + [guid]::NewGuid().ToString('N'))
$oldPythonPath = $env:PYTHONPATH
try {
    [void][IO.Directory]::CreateDirectory($stage)
    & (Join-Path $project 'build.ps1') -BuildDirectory $stage -DirectoryBundle
    $payload = Join-Path $stage 'MotorCAN-Studio'
    $licenses = Join-Path $payload 'licenses'
    $env:PYTHONPATH = (Join-Path $project '.packages')
    & python (Join-Path $PSScriptRoot 'collect_licenses.py') $licenses
    if ($LASTEXITCODE -ne 0) { throw 'Unable to collect third-party license notices.' }
    foreach ($notice in @('Third-Party-Notices.txt', 'lgpl-3.0.txt', 'gpl-3.0.txt')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $notice) -Destination $licenses
    }

    Copy-Item -LiteralPath (Join-Path (Split-Path -Parent $InnoCompiler) 'license.txt') -Destination (Join-Path $licenses 'Inno-Setup-LICENSE.txt')

    $script = Join-Path $PSScriptRoot 'MotorCAN-Studio.iss'
    & $InnoCompiler "/DAppVersion=$Version" "/DPayload=$payload" "/O$stage" $script
    if ($LASTEXITCODE -ne 0) { throw 'Inno Setup build failed.' }
    $filename = "MotorCAN-Studio-$Version-Setup-x64.exe"
    $dist = Join-Path $project 'dist'
    [void][IO.Directory]::CreateDirectory($dist)
    $release = Join-Path $dist $filename
    Copy-Item -LiteralPath (Join-Path $stage $filename) -Destination $release -Force
    Get-ChildItem -LiteralPath $dist -File | Where-Object {
        $_.Name -ne $filename -and $_.Name -match '^MotorCAN-Studio-\d+(?:\.\d+){1,3}-(?:Setup-)?x64\.exe$'
    } | Remove-Item
    Get-FileHash -LiteralPath $release -Algorithm SHA256
}
finally {
    $env:PYTHONPATH = $oldPythonPath
    if (Test-Path -LiteralPath $stage) {
        $resolved = (Resolve-Path -LiteralPath $stage).Path
        if ($resolved -eq $stage -and (Split-Path -Parent $resolved) -eq $buildRoot) {
            Remove-Item -LiteralPath $resolved -Recurse -Force
        }
    }
}

