<#
.SYNOPSIS
    Runs all repository quality, type, compilation, test, and migration head checks.
.DESCRIPTION
    Always invokes tools from .venv\Scripts\ (never global `python`).
    Fails fast with a non-zero exit code if any step fails.
#>
[CmdletBinding()]
param(
    [switch]$SkipTests,
    [switch]$SkipAlembic
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$PlatformDir = Split-Path -Parent $ScriptDir
$RepoRoot = Split-Path -Parent $PlatformDir
$ScriptsDir = Join-Path $RepoRoot ".venv\Scripts"

$VenvPython = Join-Path $ScriptsDir "python.exe"
$Ruff = Join-Path $ScriptsDir "ruff.exe"
$Mypy = Join-Path $ScriptsDir "mypy.exe"
$Pytest = Join-Path $ScriptsDir "pytest.exe"
$Alembic = Join-Path $ScriptsDir "alembic.exe"

foreach ($tool in @($VenvPython, $Ruff, $Mypy, $Pytest, $Alembic)) {
    if (-not (Test-Path -LiteralPath $tool)) {
        Write-Error "Required venv tool missing: '$tool'."
        exit 1
    }
}

function Invoke-CheckStep {
    param(
        [Parameter(Mandatory = $true)][string]$Label,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )
    Write-Host "==> $Label"
    & $Command
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Check failed: $Label (exit code $LASTEXITCODE)."
        exit $LASTEXITCODE
    }
}

Push-Location $RepoRoot
try {
    Invoke-CheckStep -Label "ruff check platform tests" -Command { & $Ruff check platform tests }
    Invoke-CheckStep -Label "mypy platform" -Command { & $Mypy platform }
    Invoke-CheckStep -Label "compileall platform" -Command { & $VenvPython -m compileall -q platform }
    if (-not $SkipTests) {
        Invoke-CheckStep -Label "pytest" -Command { & $Pytest -q }
    }
    if (-not $SkipAlembic) {
        Invoke-CheckStep -Label "alembic heads" -Command { & $Alembic heads }
    }
    Write-Host "All checks passed."
    exit 0
} finally {
    Pop-Location
}
