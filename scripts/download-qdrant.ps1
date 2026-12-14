param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "native-runtime.ps1")
$ProjectRoot = Get-CedarProjectRoot $PSScriptRoot
$TargetDirectory = Join-Path $ProjectRoot "tools\qdrant"
$Target = Get-CedarQdrantPath $ProjectRoot
$Version = "1.18.3"

if ((Test-Path -LiteralPath $Target) -and -not $Force) {
    Write-Host "Native Qdrant already exists: $Target"
    exit 0
}

$TemporaryDirectory = Join-Path $ProjectRoot "tmp\qdrant-download"
$Archive = Join-Path $TemporaryDirectory "qdrant.zip"
$Extracted = Join-Path $TemporaryDirectory "extracted"
New-Item -ItemType Directory -Force -Path $TemporaryDirectory, $Extracted, $TargetDirectory | Out-Null
Remove-Item -LiteralPath $Archive -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $Extracted -Force -Recurse -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path $Extracted | Out-Null

$Uri = "https://github.com/qdrant/qdrant/releases/download/v$Version/qdrant-x86_64-pc-windows-msvc.zip"
Write-Host "Downloading native Qdrant v$Version to $TargetDirectory..."
Invoke-WebRequest -Uri $Uri -OutFile $Archive -UseBasicParsing
Expand-Archive -LiteralPath $Archive -DestinationPath $Extracted -Force
$Binary = Get-ChildItem -LiteralPath $Extracted -Recurse -Filter "qdrant.exe" -File | Select-Object -First 1
if (-not $Binary) {
    throw "The Qdrant archive did not contain qdrant.exe."
}
Copy-Item -LiteralPath $Binary.FullName -Destination $Target -Force
Remove-Item -LiteralPath $Archive -Force
Remove-Item -LiteralPath $Extracted -Force -Recurse
Write-Host "Native Qdrant installed: $Target"
