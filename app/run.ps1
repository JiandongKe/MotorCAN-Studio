$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
$oldPythonPath = $env:PYTHONPATH
try {
    if (Test-Path -LiteralPath .packages) { $env:PYTHONPATH = (Resolve-Path -LiteralPath .packages).Path }
    python app.py @args
    if ($LASTEXITCODE -ne 0) { throw 'MotorCan exited with an error.' }
}
finally {
    $env:PYTHONPATH = $oldPythonPath
    Pop-Location
}
