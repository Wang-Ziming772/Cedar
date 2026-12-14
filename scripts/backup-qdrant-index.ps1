param(
    [switch]$Force,
    [string]$StorageRoot
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "native-runtime.ps1")
$ProjectRoot = Get-CedarProjectRoot $PSScriptRoot
$StorageRoot = if ($StorageRoot) { [IO.Path]::GetFullPath($StorageRoot) } else { $ProjectRoot }
$Source = Get-CedarQdrantStoragePath $StorageRoot
$BackupRoot = Join-Path $StorageRoot "data\backups"
$Marker = Join-Path $BackupRoot "qdrant-native-backup-path.txt"

if (-not (Test-Path -LiteralPath $Source)) {
    Write-Host "No existing Qdrant storage found; backup is not needed."
    exit 0
}

if ((Test-Path -LiteralPath $Marker) -and -not $Force) {
    Write-Host "Existing Qdrant backup retained: $(Get-Content -LiteralPath $Marker -Raw)"
    exit 0
}

New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null
$Stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$Destination = Join-Path $BackupRoot "qdrant-before-native-$Stamp"
Copy-Item -LiteralPath $Source -Destination $Destination -Recurse -Force
Set-Content -LiteralPath $Marker -Value $Destination -Encoding UTF8
Write-Host "Qdrant index backup created: $Destination"
