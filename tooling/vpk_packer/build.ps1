# Rebuild vpk.exe, vpk.dll, unvpk.dll and assetsrv.dll and copy them to tooling\.
#
# Local paths (cargo registry, rustup, this folder) are remapped so they do not
# end up inside the binaries.  RUSTFLAGS replaces the flags from
# .cargo\config.toml, so crt-static is repeated here.

[CmdletBinding()]
param([switch]$Test)

$ErrorActionPreference = "Stop"
$cargoHome = if ($env:CARGO_HOME) { $env:CARGO_HOME } else { Join-Path $env:USERPROFILE ".cargo" }
$sysroot = (rustc --print sysroot).Trim()
$sep = [string][char]0x1f
$oldFlags = $env:CARGO_ENCODED_RUSTFLAGS
$oldTarget = $env:CARGO_TARGET_DIR
# aegis_vm keeps one random seed per "target" folder.  Plain cargo runs use
# other flags and would replace it, leaving unvpk.dll unable to decrypt its own
# bytecode, so this build has a folder of its own (it must be named "target").
$env:CARGO_TARGET_DIR = Join-Path $PSScriptRoot "build\target"
$env:CARGO_ENCODED_RUSTFLAGS = @(
    "-Ctarget-feature=+crt-static"
    "--remap-path-prefix=$env:USERPROFILE=~"
    "--remap-path-prefix=$cargoHome=cargo"
    "--remap-path-prefix=$sysroot=rust"
    "--remap-path-prefix=$PSScriptRoot=vpk_packer"
) -join $sep

Push-Location $PSScriptRoot
try {
    cargo build --release
    if ($LASTEXITCODE -ne 0) { throw "cargo build failed ($LASTEXITCODE)" }
    if ($Test) {
        cargo test --release --workspace
        if ($LASTEXITCODE -ne 0) { throw "cargo test failed ($LASTEXITCODE)" }
    }
    $out = Split-Path $PSScriptRoot
    foreach ($name in "vpk.exe", "vpk.dll", "unvpk.dll", "assetsrv.dll") {
        Copy-Item (Join-Path $env:CARGO_TARGET_DIR "release\$name") (Join-Path $out $name) -Force
        Write-Host "copied $name -> $out"
    }

    # A previous exe build leaves the vpk.dll SHA-256 baked in these generated
    # modules; refresh it, or the packer refuses the new DLL as tampered.
    $hash = (Get-FileHash (Join-Path $out "vpk.dll") -Algorithm SHA256).Hash.ToLower()
    foreach ($dir in "cli", "gui") {
        $module = Join-Path (Split-Path $out) "$dir\_pytopyx_dll_hashes.py"
        if (Test-Path -LiteralPath $module) {
            [IO.File]::WriteAllText($module, "_VPK_DLL_SHA256 = '$hash'`n")
            Write-Host "refreshed vpk.dll hash in $module"
        }
    }
} finally {
    Pop-Location
    $env:CARGO_ENCODED_RUSTFLAGS = $oldFlags
    $env:CARGO_TARGET_DIR = $oldTarget
}
