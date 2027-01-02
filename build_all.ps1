# Builds everything: npm -> cargo -> python.
#
#   1. npm run build           Svelte page -> gui\native\static
#   2. cargo build             native window (the page is compiled in)
#   3. copy appkit.dll      -> tooling\appkit.pyd
#   4. python exe\build.py  -> dist\pytopyx (pytopyx.exe, pytopyx-gui.exe)
#
# Usage:
#   .\build_all.ps1                full chain
#   .\build_all.ps1 -SkipFrontend  keep static\, rebuild Rust + Python
#   .\build_all.ps1 -SkipRust      reuse appkit.pyd, only rebuild Python
#   .\build_all.ps1 -SkipPython    stop after tooling\appkit.pyd
#   .\build_all.ps1 -Smoke         also run the native window smoke test

[CmdletBinding()]
param(
    [switch]$SkipFrontend,
    [switch]$SkipRust,
    [switch]$SkipPython,
    [switch]$Smoke
)

$ErrorActionPreference = "Stop"
$PytoPyx = $PSScriptRoot
$Native = Join-Path $PytoPyx "gui\native"
$Python = Join-Path $PytoPyx ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $Python)) { $Python = "python" }

function Step([string]$msg) {
    Write-Host "`n=== $msg ===" -ForegroundColor Cyan
}

# A running program locks its files, and closing it could break a build.
$Programs = Join-Path $PytoPyx "dist\pytopyx\*"
if (-not $SkipPython -and (Get-Process pytopyx, pytopyx-gui -ErrorAction SilentlyContinue |
        Where-Object Path -like $Programs)) {
    throw "PytoPyx from dist\pytopyx is running, close it first"
}

# --- 1. Frontend (Svelte -> static) -----------------------------------------
if (-not $SkipFrontend) {
    Step "npm run build (frontend)"
    Push-Location (Join-Path $Native "frontend")
    try {
        if (-not (Test-Path node_modules)) {
            npm ci
            if ($LASTEXITCODE -ne 0) { throw "npm ci failed ($LASTEXITCODE)" }
        }
        npm run build
        if ($LASTEXITCODE -ne 0) { throw "npm run build failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
    }
}

# --- 2. Rust window (appkit.dll -> tooling\appkit.pyd) -----------------------
$pydDst = Join-Path $PytoPyx "tooling\appkit.pyd"
if (-not $SkipRust) {
    Step "cargo build --release (gui\native)"
    # Keep local paths out of the binary.  These flags replace the ones from
    # .cargo\config.toml, so crt-static is repeated here.
    $cargoHome = if ($env:CARGO_HOME) { $env:CARGO_HOME } else { Join-Path $env:USERPROFILE ".cargo" }
    $oldFlags = $env:CARGO_ENCODED_RUSTFLAGS
    $env:CARGO_ENCODED_RUSTFLAGS = @(
        "-Ctarget-feature=+crt-static"
        "--remap-path-prefix=$env:USERPROFILE=~"
        "--remap-path-prefix=$cargoHome=cargo"
        "--remap-path-prefix=$((rustc --print sysroot).Trim())=rust"
        "--remap-path-prefix=$Native=gui"
    ) -join [string][char]0x1f
    Push-Location $Native
    try {
        cargo build --release
        if ($LASTEXITCODE -ne 0) { throw "cargo build failed ($LASTEXITCODE)" }
    } finally {
        Pop-Location
        $env:CARGO_ENCODED_RUSTFLAGS = $oldFlags
    }
    Copy-Item -LiteralPath (Join-Path $Native "target\release\appkit.dll") -Destination $pydDst -Force
    Write-Host "copied appkit.dll -> $pydDst"
} elseif (-not (Test-Path -LiteralPath $pydDst)) {
    throw "appkit.pyd missing: $pydDst (cannot skip rust)"
}
if ($SkipPython) { return }

# --- 3. Both programs -> dist\pytopyx ------------------------------------------
Step "python exe\build.py"
Push-Location $PytoPyx
try {
    & $Python exe\build.py
    if ($LASTEXITCODE -ne 0) { throw "exe\build.py failed ($LASTEXITCODE)" }
} finally {
    Pop-Location
}

# --- 4. Optional smoke test ----------------------------------------------------
if ($Smoke) {
    Step "smoke: PYTOPYX_GUI_SMOKE roundtrip"
    Push-Location $PytoPyx
    try {
        $env:PYTOPYX_GUI_SMOKE = "1"
        & $Python -m pytest tests\test_gui.py::test_native_window_roundtrip -v
        if ($LASTEXITCODE -ne 0) { throw "smoke test failed ($LASTEXITCODE)" }
        Remove-Item Env:PYTOPYX_GUI_SMOKE -ErrorAction SilentlyContinue
    } finally {
        Pop-Location
    }
}

Step "done: $(Join-Path $PytoPyx 'dist\pytopyx')"