# Registers the interactive task "GeoOcrHelper" that performs OCR for the pipeline (see scripts/ocr_helper.ps1).
#
# /IT = "interactive only": the task runs only while the current user is logged on, in that user's desktop session, which is what
# Windows.Media.Ocr needs. It has no trigger of its own that matters (a far-future one-time trigger is required by schtasks);
# the pipeline starts it with `schtasks /run /tn GeoOcrHelper`. No password is stored, no administrator rights are needed.
#
# Usage:  powershell -ExecutionPolicy Bypass -File scripts\register_ocr_helper_task.ps1 [-Remove]
param([switch]$Remove)
$name = 'GeoOcrHelper'
if ($Remove) { schtasks /Delete /TN $name /F; exit $LASTEXITCODE }
$script = Join-Path $PSScriptRoot 'ocr_helper.ps1'
# The repository path can contain spaces (OneDrive folder): schtasks needs the inner quotes escaped as \" inside /TR.
$action = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"' + $script + '\"'
schtasks /Create /TN $name /TR $action /SC ONCE /SD 01/01/2030 /ST 00:00 /IT /F
exit $LASTEXITCODE
