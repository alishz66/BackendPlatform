<#
.SYNOPSIS
    Starts the Backend Core Platform ASGI app locally using the repository .venv.
.DESCRIPTION
    Always invokes .venv\Scripts\python.exe (never global `python`).
    Default factory `core.main:create_app --factory` boots with zero external DB/Redis/AI creds.
#>
[CmdletBinding()]
param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8000,
    [string]$AppTarget = "core.main:create_app",
    [switch]$FullDev,
    [switch]$NoFactory,
    [switch]$Reload,
    [switch]$CheckOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ($FullDev) {
    $AppTarget = "core.dev_runtime:create_local_dev_app"
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PlatformDir = Split-Path -Parent $ScriptDir
$RepoRoot = Split-Path -Parent $PlatformDir
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Error "Virtual environment Python not found at '$VenvPython'. Create it with: py -3 -m venv .venv"
    exit 1
}

$SrcDir = Join-Path $PlatformDir "src"
$PkgDir = Join-Path $PlatformDir "packages"
if ($env:PYTHONPATH) {
    $env:PYTHONPATH = "$SrcDir;$PkgDir;$($env:PYTHONPATH)"
} else {
    $env:PYTHONPATH = "$SrcDir;$PkgDir"
}

if ($CheckOnly) {
    & $VenvPython -c "import platform; import core.main; print('ok', platform.python_version())"
    exit $LASTEXITCODE
}

$UvicornArgs = @("-m", "uvicorn", $AppTarget, "--host", $BindHost, "--port", "$Port")
if (-not $NoFactory) {
    $UvicornArgs += "--factory"
}
if ($Reload) {
    $UvicornArgs += "--reload"
}

Write-Host "Starting Backend Core Platform at http://${BindHost}:${Port} (target: ${AppTarget})..."
if ($FullDev) {
    Write-Host "Demo UI:    http://${BindHost}:${Port}/demo"
    Write-Host "Swagger UI: http://${BindHost}:${Port}/docs"
    Write-Host "ReDoc:      http://${BindHost}:${Port}/redoc"
}
Push-Location $RepoRoot
try {
    & $VenvPython @UvicornArgs
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
