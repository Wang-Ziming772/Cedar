param(
    [ValidatePattern('^[a-f0-9]{32}$')][string]$OwnerId,
    [string]$ProfileRoot
)

$ErrorActionPreference = "Stop"
. (Join-Path $PSScriptRoot "native-runtime.ps1")
$ProjectRoot = Get-CedarProjectRoot $PSScriptRoot
$ProfileRoot = if ($ProfileRoot) { [IO.Path]::GetFullPath($ProfileRoot) } else { $ProjectRoot }
$RuntimePath = Get-CedarRuntimePath $ProfileRoot
$Python = [System.IO.Path]::GetFullPath((Get-CedarPythonPath $ProjectRoot))
$Qdrant = [System.IO.Path]::GetFullPath((Get-CedarQdrantPath $ProjectRoot))
$QdrantConfig = [System.IO.Path]::GetFullPath((Get-CedarQdrantConfigPath $ProjectRoot))
if ($ProfileRoot -ne $ProjectRoot) { $QdrantConfig = Join-Path $RuntimePath "qdrant.production.yaml" }
$HttpPort = Get-CedarHttpPort $ProfileRoot
$QdrantEndpoint = Get-CedarQdrantEndpoint $ProfileRoot
$Stopped = [System.Collections.Generic.HashSet[int]]::new()

function Stop-CedarOwnedProcess {
    param(
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][ValidateSet("api", "qdrant")][string]$Kind,
        [string]$ExpectedStartTimeUtc,
        [switch]$RequireProjectArgument
    )
    if ($Stopped.Contains($ProcessId) -or -not $ExpectedStartTimeUtc) { return }
    $Process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (-not $Process) { return }
    try {
        # Pin the OS object before checking its start time, executable and arguments.
        # The caller may be looking at a stale identity file or a recycled port.
        $null = $Process.Handle
        if ($Process.HasExited -or $Process.StartTime.ToUniversalTime().Ticks -ne
            [datetime]::Parse($ExpectedStartTimeUtc).ToUniversalTime().Ticks) { return }
        if (-not (Test-CedarOwnedProcess -ProcessId $ProcessId -Kind $Kind -ExpectedStartTimeUtc $ExpectedStartTimeUtc -RequireProjectArgument:$RequireProjectArgument)) {
            Write-Host "[WARN] Leaving unrelated process $ProcessId running."
            return
        }
        Write-Host "Stopping Cedar $Kind process (PID $ProcessId)..."
        if (-not $Process.HasExited) {
            $Closing = $Process.CloseMainWindow()
            if (-not ($Closing -and $Process.WaitForExit(3000)) -and -not $Process.HasExited) {
                $Process.Kill()
            }
            if (-not $Process.WaitForExit(5000)) { throw "Cedar $Kind has not exited." }
        }
        [void]$Stopped.Add($ProcessId)
    } catch [System.InvalidOperationException] {
        if (-not $Process.HasExited) { throw }
    } finally {
        $Process.Dispose()
    }
}

function Stop-CedarFromIdentityFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][ValidateSet("api", "qdrant")][string]$Kind
    )
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return }
    try { $Identity = Read-CedarProcessIdentity -Path $Path } catch {
        Write-Host "[WARN] Ignoring invalid Cedar identity file: $Path"
        if (-not $OwnerId) { Remove-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue }
        return
    }
    if ($OwnerId) {
        $RecordedOwner = $Identity.PSObject.Properties['OwnerId']
        if (-not $RecordedOwner -or $RecordedOwner.Value -cne $OwnerId) { return }
    }
    $RecordedRoot = [System.IO.Path]::GetFullPath([string]$Identity.ProjectRoot)
    if (-not $RecordedRoot.Equals($ProjectRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
        Write-Host "[WARN] Ignoring identity file for another Cedar project."
        if (-not $OwnerId) { Remove-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue }
        return
    }
    if ([string]$Identity.Kind -ne $Kind) { return }
    if ($Kind -eq "api" -and [int]$Identity.HttpPort -ne $HttpPort) { return }
    if ($Kind -eq "qdrant" -and -not (
        [System.IO.Path]::GetFullPath([string]$Identity.ConfigPath).Equals(
            $QdrantConfig, [System.StringComparison]::OrdinalIgnoreCase
        )
    )) { return }
    if ($OwnerId -and $Kind -eq "api") {
        return (Request-CedarDesktopShutdown -Identity $Identity -Path $Path)
    }
    Stop-CedarOwnedProcess -ProcessId ([int]$Identity.ProcessId) -Kind $Kind -ExpectedStartTimeUtc ([string]$Identity.StartTimeUtc) -RequireProjectArgument:($Kind -eq "api")
    if (-not (Get-Process -Id ([int]$Identity.ProcessId) -ErrorAction SilentlyContinue)) {
        Remove-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    }
}

function Request-CedarDesktopShutdown {
    param($Identity, [string]$Path)
    $ApiPid = [int]$Identity.ProcessId
    $Api = Get-Process -Id $ApiPid -ErrorAction SilentlyContinue
    if (-not $Api) {
        Remove-Item -LiteralPath $Path -Force
        return 0
    }
    try {
        $null = $Api.Handle
        if ($Api.HasExited) { return 0 }
        $Record = Get-CedarProcessRecord -ProcessId $ApiPid
        if (-not $Identity.StartTimeUtc -or -not (
            Test-CedarOwnedProcess -ProcessId $ApiPid -Kind api -ExpectedStartTimeUtc $Identity.StartTimeUtc -RequireProjectArgument
        ) -or -not (
            Test-CedarCommandArgument -CommandLine $Record.CommandLine -Name "--owner-id" -Value $OwnerId
        )) {
            throw "The desktop API process identity changed. Cedar left it running."
        }
        $RequestId = [Guid]::NewGuid().ToString('N')
        $Request = Join-Path $RuntimePath "desktop-$OwnerId.stop"
        $TemporaryRequest = Join-Path $RuntimePath "desktop-$OwnerId.$RequestId.tmp"
        $Response = Join-Path $RuntimePath "desktop-$OwnerId.$RequestId.result"
        try {
            [IO.File]::WriteAllText($TemporaryRequest, $RequestId, [Text.Encoding]::ASCII)
            Move-Item -LiteralPath $TemporaryRequest -Destination $Request -Force
            $Deadline = [DateTime]::UtcNow.AddSeconds(20)
            while (-not $Api.WaitForExit(250)) {
                if (Test-Path -LiteralPath $Response -PathType Leaf) {
                    $Status = Get-Content -LiteralPath $Response -Raw
                    if ($Status -eq "busy") { return 3 }
                    if ($Status -eq "unavailable") { throw "Cedar could not check active work. The API was left running." }
                }
                if ([DateTime]::UtcNow -gt $Deadline) {
                    throw "Cedar is taking longer to shut down. Wait, then try exiting again."
                }
            }
        } finally {
            Remove-Item -LiteralPath $Request, $TemporaryRequest, $Response -Force -ErrorAction SilentlyContinue
        }
        Remove-Item -LiteralPath $Path -Force
        return 0
    } finally {
        $Api.Dispose()
    }
}

function Stop-CedarFromPort {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][ValidateSet("api", "qdrant")][string]$Kind
    )
    $Owners = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($Owner in @($Owners)) {
        $ObservedStartTimeUtc = Get-CedarProcessStartTimeUtc -ProcessId ([int]$Owner)
        if ($ObservedStartTimeUtc) {
            Stop-CedarOwnedProcess -ProcessId ([int]$Owner) -Kind $Kind -ExpectedStartTimeUtc $ObservedStartTimeUtc
        }
    }
}

New-Item -ItemType Directory -Force -Path $RuntimePath | Out-Null
if ($OwnerId) {
    $StartLock = [IO.File]::Open((Join-Path $RuntimePath "startup.lock"), "OpenOrCreate", "ReadWrite", "None")
    try {
        $Result = Stop-CedarFromIdentityFile -Path (Join-Path $RuntimePath "cedar-api.pid.json") -Kind api
        if ($Result -eq 3) { exit 3 }

        # A Qdrant process can be shared with an API attached during this session.
        $AppListener = Get-NetTCPConnection -State Listen -LocalPort $HttpPort -ErrorAction SilentlyContinue
        if (-not $AppListener) {
            Stop-CedarFromIdentityFile -Path (Join-Path $RuntimePath "qdrant.pid.json") -Kind qdrant
        } else {
            Write-Host "An API is still listening. Its Qdrant process was left running."
        }
        Write-Host "Cedar desktop session has stopped."
        exit 0
    } finally {
        $StartLock.Dispose()
    }
}
Stop-CedarFromPort -Port $HttpPort -Kind api
Stop-CedarFromIdentityFile -Path (Join-Path $RuntimePath "cedar-api.pid.json") -Kind api
Stop-CedarFromIdentityFile -Path (Join-Path $RuntimePath "qdrant.pid.json") -Kind qdrant
Stop-CedarFromPort -Port $QdrantEndpoint.HttpPort -Kind qdrant

$ApiStillOwned = @(Get-NetTCPConnection -State Listen -LocalPort $HttpPort -ErrorAction SilentlyContinue |
    Where-Object { Test-CedarOwnedProcess -ProcessId ([int]$_.OwningProcess) -Kind api })
$QdrantStillOwned = @(Get-NetTCPConnection -State Listen -LocalPort $QdrantEndpoint.HttpPort -ErrorAction SilentlyContinue |
    Where-Object { Test-CedarOwnedProcess -ProcessId ([int]$_.OwningProcess) -Kind qdrant })
if ($ApiStillOwned.Count -gt 0 -or $QdrantStillOwned.Count -gt 0) {
    throw "One or more Cedar processes are still listening after shutdown."
}
Write-Host "Cedar has been completely stopped."
