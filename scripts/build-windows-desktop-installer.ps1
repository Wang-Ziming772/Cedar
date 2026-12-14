param([switch]$SkipFrontend, [string]$PythonPath)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Output = Join-Path $ProjectRoot "dist\windows"
$Binaries = Join-Path $Output "desktop"
$Cache = Join-Path $ProjectRoot "tmp\cedar-desktop-downloads"
$Build = Join-Path $ProjectRoot ("tmp\cedar-desktop-package-" + [Guid]::NewGuid().ToString("N"))
$Compiler = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"
$Python = if ($PythonPath) { [IO.Path]::GetFullPath($PythonPath) } else { Join-Path $ProjectRoot ".venv\Scripts\python.exe" }
if (-not (Test-Path -LiteralPath $Python)) { throw "Run the project dependency setup before building an installer." }

& (Join-Path $PSScriptRoot "build-windows-desktop.ps1") -SkipFrontend:$SkipFrontend -OutputDirectory $Binaries
New-Item -ItemType Directory -Path $Build -Force | Out-Null
function Get-CachedAsset([string]$Name, [string]$Url) {
    $Path = Join-Path $Cache $Name
    if (-not (Test-Path -LiteralPath $Path)) {
        & curl.exe -fsSL --retry 2 --max-time 180 -o "$Path.part" $Url
        if ($LASTEXITCODE) { throw "Download failed: $Name" }
        Move-Item -LiteralPath "$Path.part" -Destination $Path
    }
    return $Path
}
$PythonZip = Get-CachedAsset "python-3.12.10-embed-amd64.zip" "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip"
if ((Get-FileHash -LiteralPath $PythonZip).Hash -ne "4ACBED6DD1C744B0376E3B1CF57CE906F9DC9E95E68824584C8099A63025A3C3") {
    throw "Python archive checksum mismatch."
}
$Bootstrapper = Get-CachedAsset "MicrosoftEdgeWebview2Setup.exe" "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
$Signature = Get-AuthenticodeSignature -LiteralPath $Bootstrapper
if ($Signature.Status -ne 'Valid' -or $Signature.SignerCertificate.Subject -notmatch 'CN=Microsoft Corporation(?:,|$)') {
    throw "Microsoft WebView2 bootstrapper signature validation failed."
}

$Stub = Join-Path $Build "CedarSetupStub.exe"
$Arguments = @(
    "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/codepage:65001",
    "/reference:System.dll", "/reference:System.Core.dll", "/reference:System.Drawing.dll",
    "/reference:System.Windows.Forms.dll", "/reference:System.IO.Compression.dll",
    "/reference:System.IO.Compression.FileSystem.dll", "/reference:Microsoft.CSharp.dll",
    "/win32icon:$ProjectRoot\assets\cedar-shortcut.ico", "/out:$Stub",
    "$ProjectRoot\launcher\ReleaseVersion.cs",
    "$ProjectRoot\launcher\Cedar.Setup\Program.cs",
    "$ProjectRoot\launcher\Cedar.Setup\SetupEngine.cs",
    "$ProjectRoot\launcher\Cedar.Desktop\DesktopInstance.cs",
    "$ProjectRoot\launcher\Cedar.Launcher\ProcessRunner.cs"
)
& $Compiler $Arguments
if ($LASTEXITCODE) { throw "Cedar Setup compilation failed." }

$PackageArgs = @(
    "--root", $ProjectRoot, "--binaries", $Binaries,
    "--stub", $Stub, "--python-zip", $PythonZip, "--webview-bootstrapper", $Bootstrapper,
    "--output", (Join-Path $Output "Cedar Setup.exe")
)
& $Python (Join-Path $PSScriptRoot "package_windows_desktop.py") @PackageArgs
if ($LASTEXITCODE) { throw "Cedar installer packaging failed." }
