# LOKI uninstaller for Windows.
#
#   powershell -ExecutionPolicy Bypass -File installer\uninstall.ps1
#       [-Prefix DIR] [-PurgeData] [-Yes]
#
# By default your data ($env:LOKI_HOME or %LOCALAPPDATA%\..\.loki) is KEPT.
# Deleting it requires -PurgeData and a typed confirmation (or -Yes).
# Models and AI runtimes are never touched.

[CmdletBinding()]
param(
    [string]$Prefix = "",
    [switch]$PurgeData,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"
function Say([string]$Message) { Write-Host $Message }

if (-not $Prefix) { $Prefix = Join-Path $env:LOCALAPPDATA "LOKI" }
$LokiHome = if ($env:LOKI_HOME) { $env:LOKI_HOME } else { Join-Path $env:USERPROFILE ".loki" }

# Stop a running LOKI (identified by its pid file).
$PidFile = Join-Path $LokiHome "run\loki.pid"
if (Test-Path $PidFile) {
    $lokiPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($lokiPid) {
        $proc = Get-Process -Id ([int]$lokiPid) -ErrorAction SilentlyContinue
        if ($proc) {
            Say "Stopping LOKI (pid $lokiPid)..."
            Stop-Process -Id $proc.Id -ErrorAction SilentlyContinue
            $proc.WaitForExit(5000) | Out-Null
        }
    }
}

$VenvPython = Join-Path $Prefix "venv\Scripts\python.exe"
if (Test-Path $VenvPython) {
    Say "Removing virtual environment $Prefix\venv"
    & $VenvPython -m pip uninstall -y loki-ai 2>$null | Out-Null
    Remove-Item -Recurse -Force (Join-Path $Prefix "venv") -ErrorAction SilentlyContinue
}

$python = Get-Command python -ErrorAction SilentlyContinue
if ($python) { & $python.Source -m pip uninstall -y loki-ai 2>$null | Out-Null }

Remove-Item -Force (Join-Path $Prefix "bin\loki.cmd") -ErrorAction SilentlyContinue
Remove-Item -Force (Join-Path $Prefix "LOKI.cmd") -ErrorAction SilentlyContinue
Say "Removed the LOKI launcher and package."

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath -and $userPath -like "*$(Join-Path $Prefix 'bin')*") {
    $newPath = ($userPath -split ';' | Where-Object { $_ -and $_ -ne (Join-Path $Prefix 'bin') }) -join ';'
    [Environment]::SetEnvironmentVariable("Path", $newPath, "User")
    Say "Removed LOKI from your user PATH."
}

if ($PurgeData) {
    if (-not (Test-Path $LokiHome)) { Say "No data directory at $LokiHome"; exit 0 }
    if (-not $Yes) {
        Say ""
        Say "This permanently deletes $LokiHome (conversations, memory, audit log, configuration)."
        Say "Models and AI runtimes are NOT touched."
        $answer = Read-Host 'Type "delete my data" to continue'
        if ($answer -ne "delete my data") { Say "Aborted. Your data was kept."; exit 1 }
    }
    Remove-Item -Recurse -Force $LokiHome
    Say "Deleted $LokiHome."
} else {
    Say ""
    Say "Your data was kept in $LokiHome."
    Say "Run again with -PurgeData to remove it."
}
