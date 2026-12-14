Set-StrictMode -Version Latest

function Get-CedarProjectRoot {
    param([Parameter(Mandatory = $true)][string]$ScriptRoot)
    return (Resolve-Path (Join-Path $ScriptRoot "..")).Path
}

function Get-CedarPythonPath {
    param([Parameter(Mandatory = $true)][string]$ProjectRoot)
    $BundledPython = Join-Path $ProjectRoot "runtime\python\python.exe"
    if (Test-Path -LiteralPath $BundledPython -PathType Leaf) { return $BundledPython }
    return Join-Path $ProjectRoot ".venv\Scripts\python.exe"
}

function Get-CedarQdrantPath {
    param([Parameter(Mandatory = $true)][string]$ProjectRoot)
    return Join-Path $ProjectRoot "tools\qdrant\qdrant.exe"
}

function Get-CedarQdrantConfigPath {
    param([Parameter(Mandatory = $true)][string]$ProjectRoot)
    $existingConfig = Join-Path $ProjectRoot "tools\qdrant\config\production.yaml"
    if (Test-Path -LiteralPath $existingConfig -PathType Leaf) {
        return $existingConfig
    }
    return Join-Path $ProjectRoot "config\qdrant\production.yaml"
}

function Get-CedarQdrantStoragePath {
    param([Parameter(Mandatory = $true)][string]$ProjectRoot)
    return Join-Path $ProjectRoot "data\qdrant"
}

function Get-CedarProjectSetting {
    param(
        [Parameter(Mandatory = $true)][string]$ProjectRoot,
        [Parameter(Mandatory = $true)][string]$Name
    )
    $Value = [Environment]::GetEnvironmentVariable($Name, 'Process')
    if ($null -ne $Value) { return $Value.Trim() }

    $EnvFile = Join-Path $ProjectRoot '.env'
    if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) { return $null }
    $Pattern = '^\s*(?:export\s+)?' + [regex]::Escape($Name) + '\s*=\s*(.*)$'
    foreach ($Line in Get-Content -LiteralPath $EnvFile) {
        if ($Line -match $Pattern) { $Value = $Matches[1].Trim() }
    }
    if ($null -eq $Value) { return $null }
    if ($Value -match '^(["''])(.*?)\1(?:\s+#.*)?$') { return $Matches[2] }
    return ($Value -replace '\s+#.*$', '').Trim()
}

function Get-CedarQdrantEndpoint {
    param([Parameter(Mandatory = $true)][string]$ProjectRoot)
    $Url = Get-CedarProjectSetting -ProjectRoot $ProjectRoot -Name 'QDRANT_URL'
    if ($null -eq $Url) { $Url = 'http://127.0.0.1:6333' }
    if ($Url -notmatch '^http://(?<address>\[[a-f0-9:.]*:[a-f0-9:.]*\]|[^:/\s?#@\\]+)(?::(?<port>[0-9]{1,5}))?/?$') {
        throw 'QDRANT_URL must be a local HTTP endpoint such as http://127.0.0.1:6333.'
    }

    $AddressText = $Matches['address']
    $Port = if ($Matches.ContainsKey('port')) { [int]$Matches['port'] } else { 6333 }
    if ($Port -lt 1 -or $Port -gt 65535) { throw 'QDRANT_URL must specify a valid HTTP port.' }

    [Net.IPAddress]$Address = $null
    if ($AddressText -eq 'localhost') {
        $Address = [Net.IPAddress]::Loopback
    } elseif (-not [Net.IPAddress]::TryParse($AddressText.Trim([char[]]'[]'), [ref]$Address) -or
        -not [Net.IPAddress]::IsLoopback($Address)) {
        throw 'QDRANT_URL must point to localhost or a loopback IP address for native Windows startup.'
    }

    $BindAddress = $Address.ToString()
    $UrlAddress = $BindAddress
    if ($Address.AddressFamily -eq [Net.Sockets.AddressFamily]::InterNetworkV6) {
        $UrlAddress = "[$BindAddress]"
    }
    return @{
        Address = $BindAddress
        HttpPort = $Port
        Url = "http://${UrlAddress}:$Port"
    }
}

function Get-CedarQdrantGrpcPort {
    param(
        [Parameter(Mandatory = $true)][int]$HttpPort,
        [Parameter(Mandatory = $true)][int]$ApiPort
    )
    $RequestedPort = $env:QDRANT__SERVICE__GRPC_PORT
    if ($null -ne $RequestedPort) {
        $Port = 0
        if (-not [int]::TryParse($RequestedPort, [ref]$Port) -or $Port -lt 1 -or $Port -gt 65535) {
            throw 'QDRANT__SERVICE__GRPC_PORT must be a valid port number.'
        }
        if ($Port -eq $HttpPort -or $Port -eq $ApiPort) {
            throw 'QDRANT__SERVICE__GRPC_PORT must differ from the Qdrant HTTP and Cedar API ports.'
        }
        if (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue) {
            throw "The configured Qdrant gRPC port $Port is occupied. Choose a free port."
        }
        return $Port
    }

    foreach ($Port in @(($HttpPort + 1), ($HttpPort - 1))) {
        if ($Port -ge 1 -and $Port -le 65535 -and $Port -ne $ApiPort -and
            -not (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)) {
            return $Port
        }
    }
    throw 'No adjacent Qdrant gRPC port is available. Set QDRANT__SERVICE__GRPC_PORT to a free port.'
}

function Test-CedarLocalUrl {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [ValidateRange(1, 30)][int]$TimeoutSeconds = 1
    )

    try {
        Invoke-WebRequest -Uri $Url -TimeoutSec $TimeoutSeconds -UseBasicParsing | Out-Null
        return $true
    } catch {
        return $false
    }
}

function Get-CedarRuntimePath {
    param([Parameter(Mandatory = $true)][string]$ProjectRoot)
    return Join-Path $ProjectRoot "data\runtime"
}

function Get-CedarHttpPort {
    param([Parameter(Mandatory = $true)][string]$ProjectRoot)
    $port = 8080
    $envPath = Join-Path $ProjectRoot ".env"
    if (Test-Path -LiteralPath $envPath) {
        Get-Content -LiteralPath $envPath | ForEach-Object {
            if ($_ -match '^\s*PROXY_HTTP_PORT\s*=\s*(\d+)\s*$') {
                $port = [int]$Matches[1]
            }
        }
    }
    return $port
}

function Get-CedarHealthUrl {
    param([Parameter(Mandatory = $true)][int]$Port)
    return "http://127.0.0.1:$Port/api/v1/health/workspace"
}

function Get-CedarProcessRecord {
    param([Parameter(Mandatory = $true)][int]$ProcessId)
    return Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
}

function Read-CedarProcessIdentity {
    param([Parameter(Mandatory = $true)][string]$Path)
    $Identity = Get-Content -LiteralPath $Path -Raw | ConvertFrom-Json
    # Recent PowerShell versions deserialize ISO timestamps as DateTime.
    # Preserve fractional seconds for the process start-time comparison.
    if ($Identity.StartTimeUtc -is [datetime]) {
        $Identity.StartTimeUtc = $Identity.StartTimeUtc.ToUniversalTime().ToString("o")
    }
    return $Identity
}

function Test-CedarCommandArgument {
    param(
        [Parameter(Mandatory = $true)][string]$CommandLine,
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Value
    )
    $Pattern = '(?i)(?:^|\s)' + [regex]::Escape($Name) + '\s+(?:"' +
        [regex]::Escape($Value) + '"|' + [regex]::Escape($Value) + ')(?:\s|$)'
    return [regex]::IsMatch($CommandLine, $Pattern)
}

function Test-CedarProcessStartTime {
    param(
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][string]$ExpectedStartTimeUtc
    )
    try {
        $Expected = [datetime]::Parse($ExpectedStartTimeUtc).ToUniversalTime()
        $Actual = (Get-Process -Id $ProcessId -ErrorAction Stop).StartTime.ToUniversalTime()
        return $Actual.Ticks -eq $Expected.Ticks
    } catch {
        return $false
    }
}

function Get-CedarProcessStartTimeUtc {
    param([Parameter(Mandatory = $true)][int]$ProcessId)
    try {
        return (Get-Process -Id $ProcessId -ErrorAction Stop).StartTime.ToUniversalTime().ToString("o")
    } catch {
        return $null
    }
}

function Test-CedarOwnedProcess {
    param(
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][ValidateSet("api", "qdrant")][string]$Kind,
        [string]$ExpectedStartTimeUtc,
        [switch]$RequireProjectArgument
    )
    $Record = Get-CedarProcessRecord -ProcessId $ProcessId
    if (-not $Record -or -not $Record.ExecutablePath) { return $false }
    $Executable = [System.IO.Path]::GetFullPath([string]$Record.ExecutablePath)
    $CommandLine = [string]$Record.CommandLine
    if ($ExpectedStartTimeUtc -and -not (
        Test-CedarProcessStartTime -ProcessId $ProcessId -ExpectedStartTimeUtc $ExpectedStartTimeUtc
    )) { return $false }
    if ($Kind -eq "qdrant") {
        return $Executable.Equals($Qdrant, [System.StringComparison]::OrdinalIgnoreCase) -and
            (Test-CedarCommandArgument -CommandLine $CommandLine -Name "--config-path" -Value $QdrantConfig)
    }
    $IsVenvPython = $Executable.Equals($Python, [System.StringComparison]::OrdinalIgnoreCase)
    # The Windows venv redirector can launch the base interpreter as the socket owner.
    # Identify that interpreter from this venv and require its explicit project argument.
    if (-not $IsVenvPython) {
        $VenvConfig = Join-Path $ProjectRoot ".venv\pyvenv.cfg"
        if (-not (Test-Path -LiteralPath $VenvConfig -PathType Leaf)) { return $false }
        $HomeLine = Get-Content -LiteralPath $VenvConfig | Where-Object { $_ -match '^home\s*=' } | Select-Object -First 1
        if (-not $HomeLine) { return $false }
        $InterpreterDir = ($HomeLine -split '=', 2)[1].Trim()
        $BasePython = [System.IO.Path]::GetFullPath((Join-Path $InterpreterDir 'python.exe'))
        if (-not $Executable.Equals($BasePython, [System.StringComparison]::OrdinalIgnoreCase)) { return $false }
        $RequireProjectArgument = $true
    }
    $ApiMatches =
        $CommandLine -match '(?i)(?:^|\s)-m\s+(?:uvicorn|scripts\.desktop_server)(?:\s|$)' -and
        $CommandLine -match '(?i)(?:^|\s)app\.main:app(?:\s|$)' -and
        (Test-CedarCommandArgument -CommandLine $CommandLine -Name "--port" -Value ([string]$HttpPort))
    if (-not $ApiMatches) { return $false }
    if ($CommandLine -match '(?i)(?:^|\s)-m\s+scripts\.desktop_server(?:\s|$)' -and
        -not (Test-CedarCommandArgument -CommandLine $CommandLine -Name "--profile-root" -Value $ProfileRoot)) {
        return $false
    }
    # New identity records additionally require the explicit project path.
    # Legacy launchers did not pass --app-dir, but their exact project-local
    # Python executable plus app target and listening port still bind them to Cedar.
    return -not $RequireProjectArgument -or (
        Test-CedarCommandArgument -CommandLine $CommandLine -Name "--app-dir" -Value $ProjectRoot
    )
}

function Assert-CedarPortOwnership {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [Parameter(Mandatory = $true)][ValidateSet("api", "qdrant")][string]$Kind
    )
    $Listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique)
    foreach ($Listener in $Listeners) {
        if (-not (Test-CedarOwnedProcess -ProcessId $Listener -Kind $Kind)) {
            throw "Port $Port is occupied by another process. Leave it running and check this installation's port settings."
        }
    }
    return $Listeners.Count -gt 0
}
