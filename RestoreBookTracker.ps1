<#
  Restore Book Tracker from a backup, then run the installer (see RestoreBookTracker.py).
  Works from the backup folder too: BackupBookTracker copies it there.
  Windows 10/11. Linux/macOS: use RestoreBookTracker.sh. All options are passed on:

    powershell -ExecutionPolicy Bypass -File .\RestoreBookTracker.ps1 --help
#>
$ErrorActionPreference = 'Stop'
$script = Join-Path $PSScriptRoot 'RestoreBookTracker.py'
$check = 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'

# The app's own venv if there is one, else the py launcher, else python on PATH.
$venv = Join-Path $PSScriptRoot 'venv\Scripts\python.exe'
$pyExe = $null; $pyArgs = @()
if (Test-Path $venv) { $pyExe = $venv }
elseif (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 -c $check 2>$null
    if ($LASTEXITCODE -eq 0) { $pyExe = 'py'; $pyArgs = @('-3') }
}
if (-not $pyExe -and (Get-Command python -ErrorAction SilentlyContinue)) {
    & python -c $check 2>$null
    if ($LASTEXITCODE -eq 0) { $pyExe = 'python' }
}
if (-not $pyExe) {
    Write-Error "Python 3.11+ not found. Install it from https://www.python.org/downloads/windows/ or run: winget install Python.Python.3.14"
}
& $pyExe @pyArgs $script @args
exit $LASTEXITCODE
