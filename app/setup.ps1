param([switch]$Build)
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $requirements = if ($Build) { 'requirements-build.txt' } else { 'requirements.txt' }
    python -m pip install --upgrade --target .packages -r $requirements
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
}
finally {
    Pop-Location
}
