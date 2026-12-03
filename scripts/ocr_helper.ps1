# OCR helper for the pipeline's optional OCR stage (src/extraction/ocr.py).
#
# Runs ONLY as the interactive scheduled task "GeoOcrHelper" (registered by scripts/register_ocr_helper_task.ps1, /IT: it runs only
# while the user is logged on). Windows.Media.Ocr is not available to a non-interactive process, which is why the pipeline does
# not call it directly.
#
# Protocol: the pipeline writes a job folder (outside the repository, under %LOCALAPPDATA%\geopolitics\ocr_jobs by default) and puts its
# path in %LOCALAPPDATA%\geopolitics\ocr_current.txt, then starts the task.
#   <job>\png\*.png   input pages
#   <job>\out\<name>.txt   recognised text (UTF-8, no BOM), or <name>.err with the error
#   <job>\STARTED     written first, so the pipeline can tell the task really ran
#   <job>\DONE        written last
# Language: en-US only (the only OCR language installed on this machine besides en-GB).
param([string]$Job = "")
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
if (-not $Job) { $Job = (Get-Content -Raw (Join-Path $env:LOCALAPPDATA 'geopolitics\ocr_current.txt')).Trim() }
# Task Scheduler starts tasks at below-normal priority; OCR ran 5-10x slower than in an interactive window (10 s/page against 1.2).
try { [System.Diagnostics.Process]::GetCurrentProcess().PriorityClass = [System.Diagnostics.ProcessPriorityClass]::Normal } catch { }
New-Item -ItemType Directory -Force (Join-Path $Job 'out') | Out-Null
"started $(Get-Date -Format o)" | Set-Content (Join-Path $Job 'STARTED') -Encoding utf8
try {
  Add-Type -AssemblyName System.Runtime.WindowsRuntime
  [void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
  [void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
  [void][Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]
  [void][Windows.Globalization.Language, Windows.Foundation, ContentType = WindowsRuntime]
  $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
  function Await($op, $type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(-1) | Out-Null; $t.Result }
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage([Windows.Globalization.Language]::new('en-US'))
  if (-not $engine) { throw 'en-US OCR engine not available' }
  foreach ($png in Get-ChildItem (Join-Path $Job 'png\*.png') | Sort-Object Name) {
    $out = Join-Path $Job "out\$($png.BaseName).txt"
    if (Test-Path $out) { continue }
    try {
      $f = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($png.FullName)) ([Windows.Storage.StorageFile])
      $s = Await ($f.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
      $d = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s)) ([Windows.Graphics.Imaging.BitmapDecoder])
      $b = Await ($d.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
      $r = Await ($engine.RecognizeAsync($b)) ([Windows.Media.Ocr.OcrResult])
      [IO.File]::WriteAllText($out, $r.Text, [Text.UTF8Encoding]::new($false))
      $s.Dispose()
    } catch {
      [IO.File]::WriteAllText((Join-Path $Job "out\$($png.BaseName).err"), $_.Exception.Message, [Text.UTF8Encoding]::new($false))
    }
  }
} catch {
  [IO.File]::WriteAllText((Join-Path $Job 'FATAL'), $_.Exception.Message, [Text.UTF8Encoding]::new($false))
}
"done $(Get-Date -Format o)" | Set-Content (Join-Path $Job 'DONE') -Encoding utf8
