param(
    [switch]$NoWait,
    [switch]$SkipPreflight,
    [ValidatePattern('^[a-f0-9]{32}$')][string]$OwnerId,
    [string]$ProfileRoot
)

$ErrorActionPreference = "Stop"
if ($OwnerId) {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $env:PYTHONIOENCODING = "utf-8"
}
. (Join-Path $PSScriptRoot "native-runtime.ps1")
$ProjectRoot = Get-CedarProjectRoot $PSScriptRoot
$ProfileRoot = if ($ProfileRoot) { [IO.Path]::GetFullPath($ProfileRoot) } else { $ProjectRoot }
Set-Location -LiteralPath $ProjectRoot
if ($ProfileRoot -ne $ProjectRoot) {
    $env:CEDAR_ENV_FILE = Join-Path $ProfileRoot ".env"
    $env:DATA_DIR = Join-Path $ProfileRoot "data"
    $env:DATABASE_URL = "sqlite+aiosqlite:///" + (Join-Path $env:DATA_DIR "app.db").Replace('\', '/')
    $env:QDRANT__STORAGE__STORAGE_PATH = Get-CedarQdrantStoragePath $ProfileRoot
}
if ((Test-Path -LiteralPath (Join-Path $ProjectRoot ".cedar-verification-readonly") -PathType Leaf) -or
    (Test-Path -LiteralPath (Join-Path $ProfileRoot ".cedar-verification-readonly") -PathType Leaf)) {
    $env:VERIFICATION_ENABLED = "false"
}
$Python = Get-CedarPythonPath $ProjectRoot
$Qdrant = Get-CedarQdrantPath $ProjectRoot
$QdrantConfig = Get-CedarQdrantConfigPath $ProjectRoot
$RuntimePath = Get-CedarRuntimePath $ProfileRoot
$QdrantConfigTemplate = $QdrantConfig
if ($ProfileRoot -ne $ProjectRoot) { $QdrantConfig = Join-Path $RuntimePath "qdrant.production.yaml" }
$HttpPort = Get-CedarHttpPort $ProfileRoot
$HealthUrl = Get-CedarHealthUrl $HttpPort
$QdrantEndpoint = Get-CedarQdrantEndpoint $ProfileRoot
$QdrantHealthUrl = $QdrantEndpoint.Url + '/healthz'
if ($QdrantEndpoint.HttpPort -eq $HttpPort) {
    throw 'QDRANT_URL must use a different port from PROXY_HTTP_PORT.'
}

function Write-CedarProcessIdentity {
    param(
        [Parameter(Mandatory = $true)][System.Diagnostics.Process]$Process,
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][hashtable]$Identity
    )
    $Identity.ProcessId = $Process.Id
    $Identity.StartTimeUtc = $Process.StartTime.ToUniversalTime().ToString("o")
    $Identity.ProjectRoot = $ProjectRoot
    if ($OwnerId) { $Identity.OwnerId = $OwnerId }
    $Identity | ConvertTo-Json -Compress | Set-Content -LiteralPath $Path -Encoding UTF8
}

New-Item -ItemType Directory -Force -Path $RuntimePath | Out-Null
try {
    $StartLock = [IO.File]::Open((Join-Path $RuntimePath "startup.lock"), "OpenOrCreate", "ReadWrite", "None")
} catch [IO.IOException] {
    throw "Another Cedar startup is in progress. Wait for it to finish."
}
try {
    $ApiListening = Assert-CedarPortOwnership -Port $HttpPort -Kind api
    $VectorListening = Assert-CedarPortOwnership -Port $QdrantEndpoint.HttpPort -Kind qdrant
    $QdrantGrpcPort = $null
    if (-not $VectorListening) {
        $QdrantGrpcPort = Get-CedarQdrantGrpcPort -HttpPort $QdrantEndpoint.HttpPort -ApiPort $HttpPort
    }
    if (-not (Test-Path -LiteralPath $Python)) {
        throw "Python virtual environment is missing: $Python"
    }
    if (-not (Test-Path -LiteralPath $Qdrant)) {
        & (Join-Path $PSScriptRoot "download-qdrant.ps1")
        if ($LASTEXITCODE -ne 0) { throw "Native Qdrant download failed." }
    }
    if (-not (Test-Path -LiteralPath $QdrantConfigTemplate)) {
        throw "Native Qdrant configuration is missing: $QdrantConfigTemplate"
    }

    if (-not $env:OMP_NUM_THREADS) { $env:OMP_NUM_THREADS = "2" }
    if (-not $env:MKL_NUM_THREADS) { $env:MKL_NUM_THREADS = $env:OMP_NUM_THREADS }
    $env:QDRANT_URL = $QdrantEndpoint.Url

    if (-not $SkipPreflight) {
        Write-Host "[1/5] Checking native Windows runtime..."
        $PreflightArgs = @('scripts/preflight.py', '--root', $ProjectRoot, '--profile-root', $ProfileRoot)
        if ($null -ne $QdrantGrpcPort) { $PreflightArgs += @('--qdrant-grpc-port', $QdrantGrpcPort) }
        & $Python @PreflightArgs
        if ($LASTEXITCODE -ne 0) { throw "Startup preflight failed." }
    }

    $QdrantLog = Join-Path $RuntimePath "qdrant.log"
    if (-not $VectorListening) {
        if ($QdrantConfig -ne $QdrantConfigTemplate) {
            Copy-Item -LiteralPath $QdrantConfigTemplate -Destination $QdrantConfig -Force
        }
        & (Join-Path $PSScriptRoot "backup-qdrant-index.ps1") -StorageRoot $ProfileRoot
        Write-Host "[2/5] Starting native Qdrant..."
        $QdrantErrorLog = Join-Path $RuntimePath "qdrant-error.log"
        $env:QDRANT__SERVICE__HOST = $QdrantEndpoint.Address
        $env:QDRANT__SERVICE__HTTP_PORT = [string]$QdrantEndpoint.HttpPort
        $env:QDRANT__SERVICE__GRPC_PORT = [string]$QdrantGrpcPort
        $QdrantProcess = Start-Process -FilePath $Qdrant -ArgumentList @("--config-path", ('"{0}"' -f $QdrantConfig)) -WorkingDirectory $ProjectRoot -WindowStyle Hidden -RedirectStandardOutput $QdrantLog -RedirectStandardError $QdrantErrorLog -PassThru
        Write-CedarProcessIdentity -Process $QdrantProcess -Path (Join-Path $RuntimePath "qdrant.pid.json") -Identity @{
            Kind = "qdrant"
            ConfigPath = [System.IO.Path]::GetFullPath($QdrantConfig)
        }
    } else {
        Write-Host "[2/5] Native Qdrant is already running."
    }

    $QdrantReady = $false
    for ($Attempt = 1; $Attempt -le 30; $Attempt++) {
        if ((Assert-CedarPortOwnership -Port $QdrantEndpoint.HttpPort -Kind qdrant) -and
            (Test-CedarLocalUrl -Url $QdrantHealthUrl)) {
            $QdrantReady = $true
            break
        }
        Start-Sleep -Milliseconds 500
    }
    if (-not $QdrantReady) {
        throw "Native Qdrant did not become ready at $QdrantHealthUrl. Check $QdrantLog"
    }
    $IdentityPath = Join-Path $RuntimePath "cedar-api.pid.json"
    $Starting = $false
    if (Test-Path -LiteralPath $IdentityPath -PathType Leaf) {
        try {
            $Identity = Read-CedarProcessIdentity -Path $IdentityPath
            $Starting = $Identity.ProjectRoot -eq $ProjectRoot -and $Identity.StartTimeUtc -and
                (Test-CedarOwnedProcess -ProcessId $Identity.ProcessId -Kind api -ExpectedStartTimeUtc $Identity.StartTimeUtc -RequireProjectArgument)
        } catch { $Starting = $false }
    }
    $ReusingApi = $ApiListening -or $Starting
    $ApiProcess = $null
    if (-not $ReusingApi) {
        Write-Host "[3/5] Applying database migrations..."
        & $Python -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw "Database migration failed." }
        # A staged search migration needs only metadata publication at startup.
        $SearchActivations = @(Get-ChildItem -LiteralPath (Join-Path $ProfileRoot "data") -Filter "activate-search-*.ready" -File)
        if ($SearchActivations.Count -gt 0) {
            & $Python scripts/reindex.py --activate-staged
            if ($LASTEXITCODE -ne 0) { throw "Search index activation failed." }
        }
        Write-Host "[4/5] Starting Cedar API and frontend..."
        $ApiLog = Join-Path $RuntimePath "cedar-api.log"
        $ApiErrorLog = Join-Path $RuntimePath "cedar-api-error.log"
        $ApiModule = if ($OwnerId) { "scripts.desktop_server" } else { "uvicorn" }
        $ApiArgs = @("-m", $ApiModule, "app.main:app", "--app-dir", ('"{0}"' -f $ProjectRoot), "--host", "127.0.0.1", "--port", $HttpPort)
        if ($OwnerId) { $ApiArgs += @("--owner-id", $OwnerId, "--profile-root", ('"{0}"' -f $ProfileRoot)) }
        $ApiProcess = Start-Process -FilePath $Python -ArgumentList $ApiArgs -WorkingDirectory $ProjectRoot -WindowStyle Hidden -RedirectStandardOutput $ApiLog -RedirectStandardError $ApiErrorLog -PassThru
        Write-CedarProcessIdentity -Process $ApiProcess -Path (Join-Path $RuntimePath "cedar-api.pid.json") -Identity @{
            Kind = "api"
            HttpPort = $HttpPort
        }
    } else {
        Write-Host "[4/5] Cedar API is already running."
    }

    if ($NoWait) { exit 0 }
    Write-Host "[5/5] Waiting for readiness at $HealthUrl"
    $Deadline = [DateTime]::UtcNow.AddSeconds(90)
    for ($Attempt = 1; $Attempt -le 300; $Attempt++) {
        if ($OwnerId -and [DateTime]::UtcNow -ge $Deadline) { break }
        if ($ApiProcess -and $ApiProcess.HasExited) {
            throw "Cedar API exited during startup. Check $ApiErrorLog"
        }
        $PortOwned = Assert-CedarPortOwnership -Port $HttpPort -Kind api
        try {
            $Report = if ($PortOwned) { Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 3 } else { $null }
            if ($Report.status -eq "ok") {
                if (-not (Assert-CedarPortOwnership -Port $HttpPort -Kind api)) { continue }
                if ($ReusingApi) {
                    Write-Host "Cedar is already ready at http://127.0.0.1:$HttpPort"
                } else {
                    Write-Host "Cedar is ready at http://127.0.0.1:$HttpPort"
                }
                exit 0
            }
        } catch { }
        Start-Sleep -Milliseconds 500
    }
    if ($OwnerId) { throw "Cedar did not become ready within 90 seconds. Check $RuntimePath" }
    throw "Cedar was not ready within 10 minutes. Check $RuntimePath"
} finally {
    $StartLock.Dispose()
}
