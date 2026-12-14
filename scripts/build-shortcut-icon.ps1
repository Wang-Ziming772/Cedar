$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$AssetDirectory = Join-Path $ProjectRoot "assets"
$IconPath = Join-Path $AssetDirectory "cedar-shortcut.ico"
New-Item -ItemType Directory -Force -Path $AssetDirectory | Out-Null

Add-Type -AssemblyName System.Drawing

function New-RoundedRectanglePath([System.Drawing.RectangleF]$Bounds, [float]$Radius) {
    $path = New-Object System.Drawing.Drawing2D.GraphicsPath
    $diameter = $Radius * 2
    $path.AddArc($Bounds.X, $Bounds.Y, $diameter, $diameter, 180, 90)
    $path.AddArc($Bounds.Right - $diameter, $Bounds.Y, $diameter, $diameter, 270, 90)
    $path.AddArc($Bounds.Right - $diameter, $Bounds.Bottom - $diameter, $diameter, $diameter, 0, 90)
    $path.AddArc($Bounds.X, $Bounds.Bottom - $diameter, $diameter, $diameter, 90, 90)
    $path.CloseFigure()
    return $path
}

$bitmap = New-Object System.Drawing.Bitmap 256, 256, ([System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
$graphics.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality

try {
    $background = New-RoundedRectanglePath ([System.Drawing.RectangleF]::new(8, 8, 240, 240)) 48
    $backgroundBrush = New-Object System.Drawing.Drawing2D.LinearGradientBrush (
        [System.Drawing.Point]::new(20, 18),
        [System.Drawing.Point]::new(236, 244),
        [System.Drawing.Color]::FromArgb(255, 18, 67, 64),
        [System.Drawing.Color]::FromArgb(255, 9, 37, 43)
    )
    $graphics.FillPath($backgroundBrush, $background)

    $glow = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(42, 83, 211, 193))
    $graphics.FillEllipse($glow, 42, 32, 172, 172)

    $documentBack = New-RoundedRectanglePath ([System.Drawing.RectangleF]::new(69, 56, 106, 130)) 15
    $documentBackBrush = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, 37, 133, 126))
    $graphics.FillPath($documentBackBrush, $documentBack)

    $document = New-RoundedRectanglePath ([System.Drawing.RectangleF]::new(88, 44, 106, 136)) 15
    $documentBrush = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, 240, 247, 238))
    $graphics.FillPath($documentBrush, $document)

    $linePen = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(255, 26, 104, 98)), 8
    $linePen.StartCap = [System.Drawing.Drawing2D.LineCap]::Round
    $linePen.EndCap = [System.Drawing.Drawing2D.LineCap]::Round
    $graphics.DrawLine($linePen, 111, 85, 170, 85)
    $graphics.DrawLine($linePen, 111, 110, 160, 110)
    $graphics.DrawLine($linePen, 111, 135, 145, 135)

    $nodePen = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(255, 98, 220, 198), 5)
    $graphics.DrawLine($nodePen, 74, 161, 109, 134)
    $graphics.DrawLine($nodePen, 181, 161, 156, 135)
    $graphics.DrawLine($nodePen, 74, 161, 128, 188)
    $graphics.DrawLine($nodePen, 181, 161, 128, 188)

    $nodeBrush = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, 248, 201, 111))
    foreach ($point in @(@(74,161), @(181,161), @(128,188))) {
        $graphics.FillEllipse($nodeBrush, $point[0] - 9, $point[1] - 9, 18, 18)
    }

    $accentBrush = New-Object System.Drawing.SolidBrush ([System.Drawing.Color]::FromArgb(255, 89, 215, 195))
    $graphics.FillEllipse($accentBrush, 179, 57, 18, 18)
    $graphics.FillEllipse($accentBrush, 57, 88, 12, 12)

    $stream = [System.IO.File]::Create($IconPath)
    try {
        $icon = [System.Drawing.Icon]::FromHandle($bitmap.GetHicon())
        try { $icon.Save($stream) }
        finally { $icon.Dispose() }
    } finally {
        $stream.Dispose()
    }
} finally {
    $graphics.Dispose()
    $bitmap.Dispose()
}

Write-Host "Built shortcut icon: $IconPath"
