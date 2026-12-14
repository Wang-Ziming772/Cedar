param(
    [switch]$SkipFrontend,
    [string]$OutputDirectory
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $ProjectRoot "dist\windows\desktop" }
$OutputDirectory = [IO.Path]::GetFullPath($OutputDirectory)
$Compiler = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path -LiteralPath $Compiler -PathType Leaf)) {
    throw "The Windows .NET Framework x64 compiler is missing."
}

if (-not $SkipFrontend) {
    Push-Location (Join-Path $ProjectRoot "desktop")
    try {
        if (-not (Test-Path -LiteralPath "node_modules\.bin\vite.cmd")) {
            & npm.cmd ci --no-audit --no-fund
            if ($LASTEXITCODE) { throw "Desktop frontend dependency restore failed." }
        }
        & npm.cmd run build
        if ($LASTEXITCODE) { throw "Desktop frontend build failed." }
    } finally {
        Pop-Location
    }
}
if (-not (Test-Path -LiteralPath "$ProjectRoot\desktop\dist\index.html")) {
    throw "The desktop frontend has not been built."
}

$Cache = Join-Path $ProjectRoot "tmp\cedar-desktop-downloads"
New-Item -ItemType Directory -Path $Cache, $OutputDirectory -Force | Out-Null
$WebViewPackage = Join-Path $Cache "webview2.nupkg"
$WebViewHash = "90778DEB1B77E36292828B4B5833C9255C27533F40E0DDD55891AE718944EDC4"
if (-not (Test-Path -LiteralPath $WebViewPackage)) {
    $Version = "1.0.4314.35"
    $PackageUrl = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$Version/microsoft.web.webview2.$Version.nupkg"
    & curl.exe -fsSL --retry 2 --max-time 120 -o "$WebViewPackage.part" $PackageUrl
    if ($LASTEXITCODE) { throw "WebView2 SDK download failed." }
    Move-Item -LiteralPath "$WebViewPackage.part" -Destination $WebViewPackage
}
$Algorithm = [Security.Cryptography.SHA256]::Create()
$PackageStream = [IO.File]::OpenRead($WebViewPackage)
try {
    $ActualHash = [BitConverter]::ToString($Algorithm.ComputeHash($PackageStream)).Replace("-", "")
} finally {
    $PackageStream.Dispose()
    $Algorithm.Dispose()
}
if ($ActualHash -ne $WebViewHash) {
    throw "WebView2 SDK checksum mismatch."
}

Add-Type -AssemblyName System.IO.Compression.FileSystem
$Sdk = [IO.Compression.ZipFile]::OpenRead($WebViewPackage)
try {
    foreach ($Relative in @(
        "lib/net462/Microsoft.Web.WebView2.Core.dll",
        "lib/net462/Microsoft.Web.WebView2.WinForms.dll",
        "runtimes/win-x64/native/WebView2Loader.dll",
        "LICENSE.txt"
    )) {
        $Entry = $Sdk.GetEntry($Relative)
        if (-not $Entry) { throw "Missing WebView2 SDK file: $Relative" }
        $Name = if ($Relative -eq "LICENSE.txt") { "WebView2-LICENSE.txt" } else { $Entry.Name }
        [IO.Compression.ZipFileExtensions]::ExtractToFile($Entry, (Join-Path $OutputDirectory $Name), $true)
    }
} finally {
    $Sdk.Dispose()
}

$SharedSources = @(
    "LauncherOptions.cs", "ProjectLayout.cs", "ProcessRunner.cs",
    "SessionLog.cs", "StartupCoordinator.cs", "ShutdownCoordinator.cs"
) | ForEach-Object { Join-Path "$ProjectRoot\launcher\Cedar.Launcher" $_ }
$DesktopSources = @("Program.cs", "DesktopInstance.cs", "DesktopWindow.cs", "FirstRunDialog.cs") |
    ForEach-Object { Join-Path "$ProjectRoot\launcher\Cedar.Desktop" $_ }
$OutputExecutable = Join-Path $OutputDirectory "Cedar.exe"
$Arguments = @(
    "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/codepage:65001",
    "/reference:System.dll", "/reference:System.Core.dll", "/reference:System.Drawing.dll",
    "/reference:System.Windows.Forms.dll",
    "/reference:$OutputDirectory\Microsoft.Web.WebView2.Core.dll",
    "/reference:$OutputDirectory\Microsoft.Web.WebView2.WinForms.dll",
    "/win32icon:$ProjectRoot\assets\cedar-shortcut.ico",
    "/win32manifest:$ProjectRoot\launcher\Cedar.Desktop\app.manifest",
    "/out:$OutputExecutable",
    "$ProjectRoot\launcher\ReleaseVersion.cs"
) + $SharedSources + $DesktopSources
& $Compiler $Arguments
if ($LASTEXITCODE) { throw "Cedar native window compilation failed." }
Copy-Item -LiteralPath "$ProjectRoot\launcher\Cedar.Desktop\App.config" -Destination "$OutputExecutable.config" -Force
Write-Host "Built $OutputExecutable"
