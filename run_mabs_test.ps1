# Thin launcher for the MABS binary test suite (Windows PowerShell 5.1+ / pwsh).
# Usage examples:
#   powershell -ExecutionPolicy Bypass -File run_mabs_test.ps1 --quick
#   powershell -ExecutionPolicy Bypass -File run_mabs_test.ps1
#   powershell -ExecutionPolicy Bypass -File run_mabs_test.ps1 --compare "C:\ffmpeg-gyan\bin\ffmpeg.exe"
#   powershell -ExecutionPolicy Bypass -File run_mabs_test.ps1 --root D:\mabs --tier 1,2
# All arguments are passed straight through to mabs_test.py (run with --help to see them).
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
if (-not $here) { $here = Split-Path -Parent $MyInvocation.MyCommand.Path }

# Find a Python 3.9+ interpreter: py launcher first, then python / python3 on PATH.
$python = $null
$pyArgs = @()
if (Get-Command py -ErrorAction SilentlyContinue) {
    try { & py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
          if ($LASTEXITCODE -eq 0) { $python = "py"; $pyArgs = @("-3") } } catch {}
}
if (-not $python) {
    foreach ($cand in @("python", "python3")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if ($cmd) {
            try { & $cand -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
                  if ($LASTEXITCODE -eq 0) { $python = $cand; break } } catch {}
        }
    }
}
if (-not $python) {
    Write-Host "ERROR: no Python 3.9+ found (tried py -3, python, python3). Install Python or add it to PATH." -ForegroundColor Red
    exit 2
}

$script = Join-Path $here "mabs_test.py"
$userArgs = @($args)
# Default root if none given and F:\mabs exists
if (-not ($userArgs -contains "--root") -and (Test-Path "F:\mabs\local64")) {
    $userArgs = @("--root", "F:\mabs") + $userArgs
}
Write-Host ("[run_mabs_test] {0} {1} {2} {3}" -f $python, ($pyArgs -join " "), $script, ($userArgs -join " "))
& $python @pyArgs $script @userArgs
exit $LASTEXITCODE
