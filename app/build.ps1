param(
    [string]$BuildDirectory = (Join-Path $PSScriptRoot '.build'),
    [switch]$DirectoryBundle
)

$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
$oldPythonPath = $env:PYTHONPATH
$oldPath = $env:Path
try {
    $pythonExe = (Get-Command python -CommandType Application | Select-Object -First 1).Source
    $pythonBase = & $pythonExe -c "import sys; print(sys.base_prefix)"
    if ($LASTEXITCODE -ne 0) { throw 'Unable to locate the Python installation.' }
    # Limit DLL discovery to this Python installation, the selected wheels and Windows.
    $env:Path = @((Split-Path -Parent $pythonExe), $pythonBase, (Join-Path $pythonBase 'DLLs'),
        (Join-Path $env:SystemRoot 'System32'), $env:SystemRoot) -join ';'
    [void][IO.Directory]::CreateDirectory($BuildDirectory)
    $BuildDirectory = (Resolve-Path -LiteralPath $BuildDirectory).Path
    if (Test-Path -LiteralPath .packages) { $env:PYTHONPATH = (Resolve-Path -LiteralPath .packages).Path }
    & $pythonExe -c "import platform, struct; assert platform.system() == 'Windows' and platform.machine().upper() in ('AMD64', 'X86_64') and struct.calcsize('P') == 8, 'Use Windows x64 Python'"
    if ($LASTEXITCODE -ne 0) { throw 'Windows x64 Python is required.' }
    $mode = if ($DirectoryBundle) { '--onedir' } else { '--onefile' }
    $configData = (Join-Path $PSScriptRoot 'configs') + ':configs'
    $icon = Join-Path $PSScriptRoot 'installer\MotorCAN-Studio.ico'
    $iconData = $icon + ':installer'
    $version = Join-Path $PSScriptRoot 'installer\version_info.txt'
    & $pythonExe -m PyInstaller --noconfirm --clean $mode --windowed --name MotorCAN-Studio `
        --workpath (Join-Path $BuildDirectory 'work') --specpath (Join-Path $BuildDirectory 'work') `
        --distpath $BuildDirectory --add-data $configData --icon $icon --add-data $iconData --version-file $version `
        --hidden-import can.interfaces.pcan --hidden-import can.interfaces.pcan.pcan (Join-Path $PSScriptRoot 'app.py')
    if ($LASTEXITCODE -ne 0) { throw 'EXE build failed.' }
}
finally {
    $env:PYTHONPATH = $oldPythonPath
    $env:Path = $oldPath
    Pop-Location
}

