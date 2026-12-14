param(
    [switch]$SkipShortcut,
    [switch]$CpuOnly,
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BuildScript = Join-Path $PSScriptRoot "build-windows-desktop.ps1"
$DownloadQdrantScript = Join-Path $PSScriptRoot "download-qdrant.ps1"
$Launcher = Join-Path $ProjectRoot "dist\windows\desktop\Cedar.exe"
$ShortcutIcon = Join-Path $ProjectRoot "assets\cedar-shortcut.ico"

& powershell -NoProfile -ExecutionPolicy Bypass -File $DownloadQdrantScript
if ($LASTEXITCODE -ne 0) {
    throw "Native Qdrant setup failed."
}

if (-not $SkipBuild) {
    & powershell -NoProfile -ExecutionPolicy Bypass -File $BuildScript
    if ($LASTEXITCODE -ne 0) {
        throw "Cedar Launcher build failed."
    }
}

if (-not (Test-Path -LiteralPath $Launcher)) {
    throw "Cedar Launcher executable was not created: $Launcher"
}

if (Test-Path -LiteralPath (Join-Path $ProjectRoot ".env") -PathType Leaf) {
    $LauncherArgs = @("--project-root", $ProjectRoot)
    if ($CpuOnly) { $LauncherArgs += "--cpu-only" }
    & $Launcher @LauncherArgs --diagnose
    if ($LASTEXITCODE -ne 0) {
        throw "Cedar diagnostics failed. Check data\logs for details."
    }
} else {
    Write-Host "New workspace. The first run will configure credentials before starting services."
}

if ($SkipShortcut) {
    Write-Host "Cedar desktop built at $Launcher. Shortcut creation skipped."
    return
}

$DesktopPath = [Environment]::GetFolderPath("Desktop")
if (-not $DesktopPath) {
    throw "The current Windows desktop path could not be resolved."
}

$ShortcutPath = Join-Path $DesktopPath "Cedar.lnk"
$Shell = New-Object -ComObject WScript.Shell
try {
    if (Test-Path -LiteralPath $ShortcutPath) {
        $Existing = $Shell.CreateShortcut($ShortcutPath)
        try {
            if ($Existing.TargetPath -ne $Launcher) {
                throw "Cedar.lnk already points to a different installation. Use -SkipShortcut or rename the existing shortcut."
            }
        } finally {
            [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($Existing)
        }
    }
    $Shortcut = $Shell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $Launcher
    $Shortcut.Arguments = "--project-root `"$ProjectRoot`""
    if ($CpuOnly) { $Shortcut.Arguments += " --cpu-only" }
    $Shortcut.WorkingDirectory = $ProjectRoot
    $Shortcut.Description = "Open Cedar desktop workspace"
    $Shortcut.IconLocation = "$ShortcutIcon,0"
    $Shortcut.Save()
} finally {
    if ($Shortcut) {
        [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($Shortcut)
    }
    [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($Shell)
}

if (-not (Test-Path -LiteralPath $ShortcutPath)) {
    throw "Cedar desktop shortcut was not created."
}

Write-Host "Desktop shortcut created: $ShortcutPath"
