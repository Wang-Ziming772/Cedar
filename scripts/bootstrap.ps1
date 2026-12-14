# Restore a clean Cedar checkout. Secrets are collected by the first-run dialog.
param(
    [switch]$SkipShortcut,
    [switch]$CpuOnly
)
$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
foreach ($CommandName in @("uv", "npm.cmd")) {
    if (-not (Get-Command $CommandName -ErrorAction SilentlyContinue)) {
        throw "$CommandName is required. See README.md for prerequisites."
    }
}

Push-Location $ProjectRoot
try {
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $ProjectRoot ".venv"
    & uv sync --frozen --no-dev --python 3.12
    if ($LASTEXITCODE) { throw "Could not restore the locked Python environment." }
    & (Join-Path $PSScriptRoot "install-windows-launcher.ps1") -SkipShortcut:$SkipShortcut -CpuOnly:$CpuOnly
    if ($LASTEXITCODE) { throw "Cedar desktop setup failed." }
    Write-Host "Open Cedar to create your local administrator and configure DeepSeek."
} finally {
    Pop-Location
}
