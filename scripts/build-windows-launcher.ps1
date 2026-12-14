param(
    [switch]$TestsOnly
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$WindowsDirectory = if ($env:WINDIR) { $env:WINDIR } else { $env:SystemRoot }
if (-not $WindowsDirectory) {
    $WindowsDirectory = [Environment]::GetEnvironmentVariable("WINDIR", "Machine")
}
$CompilerCandidates = @(
    "$WindowsDirectory\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    "$WindowsDirectory\Microsoft.NET\Framework\v4.0.30319\csc.exe"
)
$Compiler = $CompilerCandidates |
    Where-Object { Test-Path -LiteralPath $_ } |
    Select-Object -First 1

if (-not $Compiler) {
    throw "Windows .NET Framework C# compiler csc.exe was not found."
}

$CoreSources = @(
    "$ProjectRoot\launcher\ReleaseVersion.cs",
    "$ProjectRoot\launcher\Cedar.Launcher\LauncherOptions.cs",
    "$ProjectRoot\launcher\Cedar.Launcher\ProjectLayout.cs"
)
$TestSupportSources = @(
    "$ProjectRoot\launcher\Cedar.Launcher\ProcessRunner.cs",
    "$ProjectRoot\launcher\Cedar.Launcher\SessionLog.cs",
    "$ProjectRoot\launcher\Cedar.Launcher\StartupCoordinator.cs",
    "$ProjectRoot\launcher\Cedar.Launcher\ShutdownCoordinator.cs"
)

foreach ($Source in ($CoreSources + $TestSupportSources)) {
    if (-not (Test-Path -LiteralPath $Source)) {
        throw "Missing launcher source file: $Source"
    }
}

if ($TestsOnly) {
    $TestDirectory = Join-Path $ProjectRoot "tmp\launcher-tests"
    New-Item -ItemType Directory -Force -Path $TestDirectory | Out-Null
    $TestExecutable = Join-Path $TestDirectory "CedarLauncherCoreTests.exe"
    $TestSource = "$ProjectRoot\launcher\Cedar.Launcher.Tests\CedarLauncherCoreTests.cs"
    $Arguments = @(
        "/nologo",
        "/target:exe",
        "/platform:x64",
        "/optimize+",
        "/codepage:65001",
        "/reference:System.dll",
        "/reference:System.Core.dll",
        "/out:$TestExecutable"
    ) + $CoreSources + $TestSupportSources + @($TestSource)

    & $Compiler $Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Cedar launcher core test compilation failed."
    }

    & $TestExecutable
    if ($LASTEXITCODE -ne 0) {
        throw "Cedar launcher core tests failed."
    }
    exit 0
}

& (Join-Path $PSScriptRoot "build-windows-desktop.ps1")
