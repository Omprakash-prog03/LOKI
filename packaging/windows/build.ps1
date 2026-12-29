<#
.SYNOPSIS
    Build LOKI for Windows: tests, executables and the LOKI-Setup.exe installer.

.DESCRIPTION
    Runs the complete build in one go:

      1. creates / reuses .venv-build and installs the desktop extra + PyInstaller
      2. runs the whole automated test suite (and fails the build if it fails)
      3. builds the two executables with PyInstaller (one folder: LOKI.exe + loki.exe)
      4. smoke-tests the frozen build (loki.exe version / doctor)
      5. compiles LOKI-Setup.exe with Inno Setup when ISCC is available

.PARAMETER SkipTests
    Skip step 2 (not recommended).

.PARAMETER NoInstaller
    Build the executables but not the installer.

.PARAMETER Python
    Interpreter used to create the build environment (default: python).

.EXAMPLE
    pwsh -File packaging\windows\build.ps1
#>
[CmdletBinding()]
param(
    [switch]$SkipTests,
    [switch]$NoInstaller,
    [string]$Python = "python"
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $RepoRoot

function Write-Step($message) {
    Write-Host ""
    Write-Host "==> $message" -ForegroundColor Cyan
}

function Fail($message) {
    Write-Host "ERROR: $message" -ForegroundColor Red
    exit 1
}

Write-Host "LOKI Windows build — $RepoRoot" -ForegroundColor Green

# --------------------------------------------------------------------------
# version (single source of truth: loki/version.py)
# --------------------------------------------------------------------------
$Version = (& $Python -c "import sys; sys.path.insert(0,'.'); from loki.version import __version__; print(__version__)").Trim()
if (-not $Version) { Fail "could not read the version from loki/version.py" }
Write-Host "version: $Version"

# --------------------------------------------------------------------------
# 1. build environment
# --------------------------------------------------------------------------
Write-Step "Preparing the build environment"
$Venv = Join-Path $RepoRoot ".venv-build"
if (-not (Test-Path $Venv)) {
    & $Python -m venv $Venv
    if ($LASTEXITCODE -ne 0) { Fail "could not create $Venv" }
}
$VenvPython = Join-Path $Venv "Scripts\python.exe"
if (-not (Test-Path $VenvPython)) { Fail "missing $VenvPython" }

& $VenvPython -m pip install --upgrade pip --quiet
& $VenvPython -m pip install --quiet "PySide6-Essentials>=6.5" "pyinstaller>=6.0"
if ($LASTEXITCODE -ne 0) { Fail "could not install the build dependencies" }

# --------------------------------------------------------------------------
# 2. tests
# --------------------------------------------------------------------------
if (-not $SkipTests) {
    Write-Step "Running the automated test suite"
    & $VenvPython -m unittest discover -s tests -t . -v
    if ($LASTEXITCODE -ne 0) { Fail "the test suite failed — not building an installer from a broken tree" }
} else {
    Write-Warning "Skipping tests (-SkipTests)"
}

# --------------------------------------------------------------------------
# 3. executables
# --------------------------------------------------------------------------
Write-Step "Building LOKI.exe and loki.exe with PyInstaller"
if (Test-Path (Join-Path $RepoRoot "build")) { Remove-Item -Recurse -Force (Join-Path $RepoRoot "build") }
if (Test-Path (Join-Path $RepoRoot "dist\LOKI")) { Remove-Item -Recurse -Force (Join-Path $RepoRoot "dist\LOKI") }

& $VenvPython -m PyInstaller --clean --noconfirm `
    --distpath (Join-Path $RepoRoot "dist") `
    --workpath (Join-Path $RepoRoot "build") `
    (Join-Path $RepoRoot "packaging\windows\loki.spec")
if ($LASTEXITCODE -ne 0) { Fail "PyInstaller failed" }

$Dist = Join-Path $RepoRoot "dist\LOKI"
foreach ($exe in @("LOKI.exe", "loki.exe")) {
    if (-not (Test-Path (Join-Path $Dist $exe))) { Fail "$exe was not produced" }
}

# --------------------------------------------------------------------------
# 4. smoke test the frozen build (the real executables, not the sources)
# --------------------------------------------------------------------------
Write-Step "Smoke-testing the frozen build"
$LokiExe = Join-Path $Dist "loki.exe"
$SmokeHome = Join-Path $env:TEMP ("loki-smoke-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$env:LOKI_HOME = $SmokeHome
try {
    $out = & $LokiExe version
    if ($LASTEXITCODE -ne 0) { Fail "loki.exe version failed" }
    Write-Host ($out -join "`n")
    if (($out -join "`n") -notmatch $Version) { Fail "loki.exe reported the wrong version" }

    & $LokiExe doctor | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "loki.exe doctor reported a problem" }

    & $LokiExe start --wait 90 | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "loki.exe start failed" }

    $statusJson = & $LokiExe status --json
    if ($LASTEXITCODE -ne 0) { Fail "loki.exe status failed" }
    $status = $statusJson | ConvertFrom-Json
    if (-not $status.engine.pid) { Fail "the engine did not report a pid" }
    Write-Host ("engine pid {0} on 127.0.0.1:{1}" -f $status.engine.pid, $status.engine.port)

    & $LokiExe stop | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "loki.exe stop failed" }
} finally {
    Remove-Item Env:\LOKI_HOME -ErrorAction SilentlyContinue
}

# --------------------------------------------------------------------------
# 5. installer
# --------------------------------------------------------------------------
if ($NoInstaller) {
    Write-Warning "Skipping the installer (-NoInstaller)"
} else {
    Write-Step "Building LOKI-Setup.exe"
    $IsccCandidates = @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
    )
    $Iscc = $IsccCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
    if (-not $Iscc) {
        $Iscc = (Get-Command iscc.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    }
    if (-not $Iscc) {
        Write-Warning "Inno Setup was not found. Install it (winget install JRSoftware.InnoSetup) and re-run,"
        Write-Warning "or compile the installer later with: iscc /DAppVersion=$Version packaging\windows\loki.iss"
        Write-Warning "The executables are ready in $Dist"
    } else {
        & $Iscc "/DAppVersion=$Version" (Join-Path $RepoRoot "packaging\windows\loki.iss")
        if ($LASTEXITCODE -ne 0) { Fail "Inno Setup failed" }
        $Installer = Join-Path $RepoRoot "dist\installer\LOKI-Setup.exe"
        if (-not (Test-Path $Installer)) { Fail "LOKI-Setup.exe was not produced" }
        Write-Host "installer: $Installer" -ForegroundColor Green
    }
}

# --------------------------------------------------------------------------
# summary
# --------------------------------------------------------------------------
Write-Host ""
Write-Host "Build finished" -ForegroundColor Green
Write-Host "  executables : $Dist"
Write-Host "                $Dist\LOKI.exe (window), $Dist\loki.exe (terminal)"
Write-Host "  installer   : $(Join-Path $RepoRoot 'dist\installer\LOKI-Setup.exe')"
Write-Host "  user data   : %LOCALAPPDATA%\LOKI (kept on uninstall unless you say otherwise)"
Write-Host ""
Write-Host "Verify the installer by hand (or see .github/workflows/windows.yml for the scripted version):"
Write-Host "  dist\installer\LOKI-Setup.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART"
Write-Host "  # new terminal:"
Write-Host "  loki version; loki status; loki doctor"
