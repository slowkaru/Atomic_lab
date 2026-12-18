param(
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    py -3.12 -m venv .venv
}

& ".venv\Scripts\python.exe" -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "pip upgrade failed; build aborted."
}
& ".venv\Scripts\python.exe" -m pip install -e ".[dev]"
if ($LASTEXITCODE -ne 0) {
    throw "Dependency installation failed; build aborted."
}

$engine = Join-Path $root "assets\engine\fairy-stockfish-x86-64.exe"
$license = Join-Path $root "assets\engine\LICENSE-Fairy-Stockfish.txt"
$nnue = Join-Path $root "assets\engine\atomic-2cf13ff256cc.nnue"
$assets = @(
    @{
        Path = $engine
        Uri = "https://github.com/fairy-stockfish/Fairy-Stockfish/releases/download/fairy_sf_14/fairy-stockfish_x86-64.exe"
        Sha256 = "28d5c18fd7352d66800d13e1fdd57ba7d64d95c38d93642fd12cbd89e9d0ed73"
    },
    @{
        Path = $nnue
        Uri = "https://drive.google.com/uc?export=download&id=1bC7T3iDft8Kbuxlu3Vm2fERxk7cOSoDy"
        Sha256 = "2cf13ff256cc591bea08e18b228533e60dc58af539e57ae7aa20c9050eec2297"
    }
)
foreach ($asset in $assets) {
    if (-not (Test-Path -LiteralPath $asset.Path)) {
        New-Item -ItemType Directory -Force (Split-Path -Parent $asset.Path) | Out-Null
        Invoke-WebRequest -Uri $asset.Uri -OutFile $asset.Path
    }
    $actualHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $asset.Path).Hash
    if ($actualHash -ne $asset.Sha256) {
        throw "Checksum mismatch for $($asset.Path). Expected $($asset.Sha256), got $actualHash."
    }
}
if (-not (Test-Path -LiteralPath $license)) {
    Invoke-WebRequest -Uri "https://raw.githubusercontent.com/fairy-stockfish/Fairy-Stockfish/fairy_sf_14/Copying.txt" -OutFile $license
}
$notice = Join-Path $root "assets\engine\THIRD-PARTY-NOTICES-ENGINE.md"
if (-not (Test-Path -LiteralPath $notice)) {
    throw "Missing engine third-party notice: $notice"
}

if (-not $SkipTests) {
    & ".venv\Scripts\python.exe" -m pytest -q
    if ($LASTEXITCODE -ne 0) {
        throw "Tests failed; build aborted."
    }
}

& ".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean AtomicLab.spec
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed."
}

$output = Join-Path $root "dist\AtomicLab\AtomicLab.exe"
if (-not (Test-Path $output)) {
    throw "Expected executable was not produced: $output"
}
$packagedEngine = Join-Path $root "dist\AtomicLab\_internal\engine"
foreach ($required in @(
    "fairy-stockfish-x86-64.exe",
    "atomic-2cf13ff256cc.nnue",
    "LICENSE-Fairy-Stockfish.txt",
    "THIRD-PARTY-NOTICES-ENGINE.md"
)) {
    if (-not (Test-Path -LiteralPath (Join-Path $packagedEngine $required))) {
        throw "Packaged engine asset is missing: $required"
    }
}
$pieceNotice = Join-Path $root "dist\AtomicLab\_internal\atomic_lab\gui\assets\pieces\cburnett\THIRD-PARTY-NOTICES.md"
if (-not (Test-Path -LiteralPath $pieceNotice)) {
    throw "Packaged piece attribution is missing: $pieceNotice"
}

$baseLibrary = Join-Path $root "dist\AtomicLab\_internal\base_library.zip"
if (-not (Test-Path -LiteralPath $baseLibrary)) {
    throw "Packaged Python standard library is missing: base_library.zip (the embedded interpreter cannot start without it)."
}
# Verify base_library.zip actually contains the startup-critical encodings package.
# NOTE: ``python -Command`` is not a valid CPython option; the interpreter needs
# ``-c`` with a single program string, otherwise it exits with "Unknown option: -C"
# and aborts an otherwise successful build.
$probe = "import zipfile; z = zipfile.ZipFile(r'$baseLibrary'); print('OK' if any(n.startswith('encodings/') for n in z.namelist()) else 'MISSING')"
$encodingsPresent = & .venv\Scripts\python.exe -c $probe
if ($LASTEXITCODE -ne 0 -or $encodingsPresent -ne 'OK') {
    throw "base_library.zip is present but does not contain the encodings package; the embedded interpreter will fail to start."
}

# Frozen storage self-test: prove the packaged executable's storage layer (the
# Windows named mutex, verified backup creation, backup verification, database
# restoration with connection reopening, disk-space admission and recovery after
# an interrupted run) still works once frozen by PyInstaller. A green test run in
# the development environment does not prove this, so the packaged binary is
# exercised directly and the build fails if any check fails.
$selfTestReport = Join-Path $root "dist\AtomicLab\self-test-report.json"
Remove-Item -LiteralPath $selfTestReport -ErrorAction SilentlyContinue
# A windowed (GUI-subsystem) executable does not block the caller with the call
# operator, so wait explicitly and read the child's exit code.
$selfTest = Start-Process -FilePath $output -ArgumentList "--self-test=$selfTestReport" -Wait -PassThru
if ($selfTest.ExitCode -ne 0) {
    throw "Packaged storage self-test failed (exit $($selfTest.ExitCode)). See $selfTestReport."
}
if (-not (Test-Path -LiteralPath $selfTestReport)) {
    throw "Packaged storage self-test did not write its report: $selfTestReport"
}
Write-Host "Packaged storage self-test passed ($selfTestReport)."

Write-Host "Built $output"
