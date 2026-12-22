# Generates assets\tjh-v3.ico (multi-size) for 同济讲堂助手.
# Design: ink rounded tile + brass graduation cap + open book + red tassel.
#
# Small sizes (< 256) are stored as 32-bit DIB (BMP) entries because the Windows
# shell does not reliably load PNG-compressed entries below 256x256; 256 is PNG.
#
# Usage: powershell -ExecutionPolicy Bypass -File .\tools\make-icon.ps1

param(
    [string]$Out = "",
    [string]$Preview = ""
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
if (-not $Out) { $Out = Join-Path $root 'assets\tjh-v3.ico' }
if (-not $Preview) { $Preview = Join-Path $root 'assets\tjh-v3.png' }

Add-Type -AssemblyName System.Drawing

function New-IconBitmap([int]$s) {
    $bmp = New-Object System.Drawing.Bitmap $s, $s, ([System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
    $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $g.Clear([System.Drawing.Color]::Transparent)
    $g.ScaleTransform(($s / 256.0), ($s / 256.0))

    $path = New-Object System.Drawing.Drawing2D.GraphicsPath
    $r = 52
    $path.AddArc(8, 8, $r, $r, 180, 90)
    $path.AddArc(248 - $r, 8, $r, $r, 270, 90)
    $path.AddArc(248 - $r, 248 - $r, $r, $r, 0, 90)
    $path.AddArc(8, 248 - $r, $r, $r, 90, 90)
    $path.CloseFigure()
    $rect = New-Object System.Drawing.RectangleF 8, 8, 240, 240
    $bg = New-Object System.Drawing.Drawing2D.LinearGradientBrush $rect, ([System.Drawing.Color]::FromArgb(255, 14, 23, 32)), ([System.Drawing.Color]::FromArgb(255, 30, 48, 64)), 45.0
    $g.FillPath($bg, $path)

    $brass = [System.Drawing.Color]::FromArgb(255, 200, 162, 74)
    $brassDark = [System.Drawing.Color]::FromArgb(255, 164, 130, 55)
    $paper = [System.Drawing.Color]::FromArgb(255, 234, 228, 214)
    $red = [System.Drawing.Color]::FromArgb(255, 208, 83, 63)

    # keep the stroke legible at 16/20/24 px
    $u = $s / 256.0
    $ringW = [Math]::Max(8.0, 1.1 / $u)
    $ring = New-Object System.Drawing.Pen $brass, ([single]$ringW)
    $g.DrawEllipse($ring, 34, 34, 188, 188)

    function P([float]$x, [float]$y) {
        New-Object System.Drawing.PointF -ArgumentList $x, $y
    }
    $capBrush = New-Object System.Drawing.SolidBrush $brass
    $cap = [System.Drawing.PointF[]]@((P 128 58), (P 204 94), (P 128 130), (P 52 94))
    $g.FillPolygon($capBrush, $cap)
    $capBody = [System.Drawing.PointF[]]@((P 100 108), (P 156 108), (P 166 142), (P 90 142))
    $bodyBrush = New-Object System.Drawing.SolidBrush $brassDark
    $g.FillPolygon($bodyBrush, $capBody)

    $tasselW = [Math]::Max(6.0, 1.0 / $u)
    $tassel = New-Object System.Drawing.Pen $brass, ([single]$tasselW)
    $tassel.StartCap = [System.Drawing.Drawing2D.LineCap]::Round
    $tassel.EndCap = [System.Drawing.Drawing2D.LineCap]::Round
    $g.DrawLine($tassel, 204, 94, 204, 128)
    $redBrush = New-Object System.Drawing.SolidBrush $red
    $dot = [Math]::Max(17.0, 2.0 / $u)
    $g.FillEllipse($redBrush, 204 - $dot / 2, 140 - $dot / 2, $dot, $dot)

    $paperBrush = New-Object System.Drawing.SolidBrush $paper
    $left = [System.Drawing.PointF[]]@((P 64 166), (P 124 151), (P 124 208), (P 64 223))
    $right = [System.Drawing.PointF[]]@((P 192 166), (P 132 151), (P 132 208), (P 192 223))
    $g.FillPolygon($paperBrush, $left)
    $g.FillPolygon($paperBrush, $right)
    $spine = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(255, 62, 78, 92)), 4
    $g.DrawLine($spine, 128, 155, 128, 206)
    if ($s -ge 32) {
        $page = New-Object System.Drawing.Pen ([System.Drawing.Color]::FromArgb(255, 150, 136, 106)), 3
        $g.DrawLine($page, 76, 181, 114, 171)
        $g.DrawLine($page, 76, 197, 114, 187)
        $g.DrawLine($page, 142, 171, 180, 181)
        $g.DrawLine($page, 142, 187, 180, 197)
    }

    $g.Dispose()
    return $bmp
}

function Get-PngBytes($bmp) {
    $ms = New-Object System.IO.MemoryStream
    $bmp.Save($ms, [System.Drawing.Imaging.ImageFormat]::Png)
    $bytes = $ms.ToArray()
    $ms.Dispose()
    return ,$bytes
}

# 32-bit DIB (BITMAPINFOHEADER + BGRA bottom-up XOR bitmap + 1bpp AND mask)
function Get-DibBytes($bmp) {
    $w = $bmp.Width
    $h = $bmp.Height
    $rect = New-Object System.Drawing.Rectangle 0, 0, $w, $h
    $data = $bmp.LockBits($rect, [System.Drawing.Imaging.ImageLockMode]::ReadOnly, [System.Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $stride = $data.Stride
    $buf = New-Object byte[] ($stride * $h)
    [System.Runtime.InteropServices.Marshal]::Copy($data.Scan0, $buf, 0, $buf.Length)
    $bmp.UnlockBits($data)

    $maskRow = [int]([Math]::Ceiling($w / 32.0) * 4)
    $maskBytes = $maskRow * $h

    $ms = New-Object System.IO.MemoryStream
    $bw = New-Object System.IO.BinaryWriter $ms
    $bw.Write([uint32]40)
    $bw.Write([int32]$w)
    $bw.Write([int32]($h * 2))
    $bw.Write([uint16]1)
    $bw.Write([uint16]32)
    $bw.Write([uint32]0)
    $bw.Write([uint32]($w * $h * 4 + $maskBytes))
    $bw.Write([int32]0)
    $bw.Write([int32]0)
    $bw.Write([uint32]0)
    $bw.Write([uint32]0)

    $row = New-Object byte[] ($w * 4)
    for ($y = $h - 1; $y -ge 0; $y--) {
        [Array]::Copy($buf, $y * $stride, $row, 0, $w * 4)
        $bw.Write($row)
    }
    # AND mask all zero: alpha in the XOR bitmap handles transparency
    if ($maskBytes -gt 0) { $bw.Write((New-Object byte[] $maskBytes)) }

    $bw.Flush()
    $bytes = $ms.ToArray()
    $bw.Dispose(); $ms.Dispose()
    return ,$bytes
}

$sizes = @(16, 20, 24, 32, 40, 48, 64, 128, 256)
$images = @()
foreach ($s in $sizes) {
    $bmp = New-IconBitmap $s
    if ($s -eq 256) {
        $data = Get-PngBytes $bmp
    } else {
        $data = Get-DibBytes $bmp
    }
    $images += ,@($s, $data)
    if ($Preview -and $s -eq 256) {
        $bmp.Save($Preview, [System.Drawing.Imaging.ImageFormat]::Png)
    }
    $bmp.Dispose()
}

$dir = Split-Path -Parent $Out
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
$fs = [System.IO.File]::Create($Out)
$bw = New-Object System.IO.BinaryWriter $fs
$bw.Write([uint16]0)
$bw.Write([uint16]1)
$bw.Write([uint16]$images.Count)
$offset = 6 + 16 * $images.Count
foreach ($img in $images) {
    $size = [int]$img[0]
    $data = [byte[]]$img[1]
    if ($size -ge 256) {
        $bw.Write([byte]0); $bw.Write([byte]0)
    } else {
        $bw.Write([byte]$size); $bw.Write([byte]$size)
    }
    $bw.Write([byte]0); $bw.Write([byte]0)
    $bw.Write([uint16]1)
    $bw.Write([uint16]32)
    $bw.Write([uint32]$data.Length)
    $bw.Write([uint32]$offset)
    $offset += $data.Length
}
foreach ($img in $images) {
    $bw.Write([byte[]]$img[1])
}
$bw.Flush(); $bw.Dispose(); $fs.Dispose()

Write-Host ("wrote " + $Out + " (" + $images.Count + " sizes, " + (Get-Item $Out).Length + " bytes)")
