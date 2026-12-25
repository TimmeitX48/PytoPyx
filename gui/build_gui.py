"""Embed-build the desktop GUI into a windowed executable (dogfood).

Produces ``dist-gui\\pytopyx-gui.exe`` with ``build_embed`` and stages the
native ``appkit.pyd`` + ``WebView2Loader.dll`` next to the executable so the
embedded app can open the Rust window.
"""

import os
import shutil
import sys
import time
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "gui"))
sys.path.insert(0, str(_REPO / "cli"))

from build_cli import _stage_docs, _stage_stdlib, _unwanted_packages  # noqa: E402
from pytopyx.compilers import (  # noqa: E402
    NO_COMPILER_MESSAGE,
    build_embed,
    discover_compilers,
    find_compiler,
)
from pytopyx.compilers.embed.cache import write_code_hashes  # noqa: E402
from pytopyx.compilers.embed.inno import _stage_inno  # noqa: E402
from pytopyx.compilers.embed.pack import _sha256_file  # noqa: E402
from pytopyx_gui._bridge import _pyd_candidates  # noqa: E402


def _dir_signature(path: Path) -> "tuple | None":
    """Cheap fingerprint of a file tree (rel name + size + mtime per file), so
    ``_stage_devkit`` can skip re-copying the unchanged ~50MB CPython headers
    (and, when configured, the MinGW toolchain) on a warm rebuild."""
    if not path.is_dir():
        return None
    entries = []
    for f in sorted(path.rglob("*")):
        if not f.is_file():
            continue
        try:
            st = f.stat()
        except OSError:
            return None
        entries.append((f.relative_to(path).as_posix(), st.st_size, st.st_mtime_ns))
    return tuple(entries)


def _copy_staged(src: Path, dst: Path, retries: int = 6) -> None:
    """Copy *src* onto *dst* resiliently.

    Real-time AV scanners briefly hold a freshly written DLL; deleting a stale
    destination and retrying with a short backoff keeps a GUI rebuild from
    dying on ``PermissionError`` mid-staging."""
    try:
        dst.unlink(missing_ok=True)
    except OSError:
        pass
    for attempt in range(retries):
        try:
            shutil.copy2(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(0.7 * (attempt + 1))


def _copy_native(out_dir: Path) -> None:
    """Stage the native runtime into ``_libs`` (next to the embedded stdlib).

    ``appkit.pyd`` is found via ``_bridge._pyd_candidates()`` (which already
    includes ``<exe>\\_libs\\appkit.pyd``) and ``WebView2Loader.dll`` resolves
    from the same directory the pyd lives in.  Legacy root-level copies are
    removed so they are not shadowed by accident.
    """
    libs = out_dir / "_libs"
    libs.mkdir(parents=True, exist_ok=True)
    for cand in _pyd_candidates():
        if cand.is_file() and cand.name == "appkit.pyd":
            _copy_staged(cand, libs / "appkit.pyd")
            print(f"PytoPyx gui: staged appkit.pyd ({cand}) -> _libs")
            break
    loader = Path(os.environ.get("PYTOPYX_GUI_LOADER", ""))
    if not loader.is_file():
        for d in (_REPO / "tooling", _REPO / "target" / "release"):
            trial = d / "WebView2Loader.dll"
            if trial.is_file():
                loader = trial
                break
    if loader.is_file():
        _copy_staged(loader, libs / "WebView2Loader.dll")
        print(f"PytoPyx gui: staged WebView2Loader.dll ({loader}) -> _libs")
    for legacy in ("appkit.pyd", "WebView2Loader.dll"):
        stale = out_dir / legacy
        if stale.is_file():
            stale.unlink()
            print(f"PytoPyx gui: removed legacy root copy {stale.name}")


def _stage_devkit(out_dir: Path) -> None:
    """Ship the Cython build prerequisites next to the exe (self-hosting).

    ``Discovery.PythonEnv.detect()`` already prefers ``<exe>\\include`` and
    ``<exe>\\libs`` (and ``<exe>\\tooling\\gcc.exe``), so the packaged GUI can
    compile and link new executables on a machine that has a C compiler but no
    full Python SDK.  Set ``PYTOPYX_GUI_BUNDLE_COMPILER=<root with bin\\gcc.exe>``
    (e.g. a w64devkit root) to also embed the whole MinGW-w64 toolchain into
    ``tooling\\``, making the bundle fully self-contained.
    """
    base = Path(sys.base_prefix)
    pyver = f"python{sys.version_info.major}{sys.version_info.minor}"

    include = out_dir / "include"
    if (base / "include" / "Python.h").is_file():
        if _dir_signature(base / "include") == _dir_signature(include):
            print("PytoPyx gui: include/ unchanged; skipping header copy")
        else:
            shutil.rmtree(include, ignore_errors=True)
            shutil.copytree(base / "include", include)
            print(f"PytoPyx gui: staged CPython headers ({base / 'include'}) -> include")
    elif include.exists() and not (include / "Python.h").is_file():
        shutil.rmtree(include, ignore_errors=True)
        print("PytoPyx gui: kept empty include/ but no Python.h", file=sys.stderr)

    libs_dir = out_dir / "libs"
    if libs_dir.is_dir():
        shutil.rmtree(libs_dir, ignore_errors=True)
    staged_lib = False
    for cand in (base / "libs" / f"{pyver}.lib", base / "libs" / f"lib{pyver}.a"):
        if cand.is_file():
            libs_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cand, libs_dir / cand.name)
            print(f"PytoPyx gui: staged import lib ({cand.name}) -> libs")
            staged_lib = True
    if not staged_lib:
        print("PytoPyx gui: no import library found in base Python; "
              "gcc will need gendef/dlltool at build time", file=sys.stderr)

    bundle_cc = os.environ.get("PYTOPYX_GUI_BUNDLE_COMPILER", "").strip()
    if bundle_cc:
        root = Path(bundle_cc)
        if not (root / "bin" / "gcc.exe").is_file():
            print(f"warning: PYTOPYX_GUI_BUNDLE_COMPILER={root} has no "
                  "bin\\gcc.exe; skipping toolchain", file=sys.stderr)
        else:
            tooling = out_dir / "tooling"
            if _dir_signature(root) == _dir_signature(tooling):
                print("PytoPyx gui: tooling/ unchanged; skipping toolchain copy")
            else:
                shutil.rmtree(tooling, ignore_errors=True)
                shutil.copytree(root, tooling)
                print(f"PytoPyx gui: staged MinGW-w64 toolchain ({root}) -> tooling")


def _stage_vpk_tools(out_dir: Path) -> None:
    """Ship the GPAK native helpers next to the exe.

    ``pack._resolve_native_tool()`` resolves explicit/env flags first, then
    ``<exe_dir>/tooling/<name>`` and ``<exe_dir>/<name>``, so a packaged GUI
    with packed assets (``--pack-assets``) finds ``vpk.dll`` (packer),
    ``unvpk.dll`` (extract reader) and ``assetsrv.dll`` (HTTP asset server)
    without any extra configuration or repo clone.
    """
    tools = out_dir / "tooling"
    for name in ("vpk.dll", "unvpk.dll", "assetsrv.dll"):
        source = None
        for d in (_REPO / "tooling", _REPO / "target" / "release"):
            cand = d / name
            if cand.is_file():
                source = cand
                break
        if source is None:
            print(f"PytoPyx gui: warning: {name} not found; cultivate it in "
                  "the Rust workspace (cargo build --release -p vpkpack, "
                  "-p unvpk, -p assetsrv) or drop it into tooling\\",
                  file=sys.stderr)
            continue
        tools.mkdir(parents=True, exist_ok=True)
        _copy_staged(source, tools / name)
        print(f"PytoPyx gui: staged {name} ({source}) -> tooling")


def _bake_vpk_hash() -> "Path | None":
    """Freeze the staged ``vpk.dll`` SHA-256 as an embedded native constant.

    ``pack._load_vpk`` (the in-GUI packer path) verifies every loaded packer
    against ``_pytopyx_dll_hashes._VPK_DLL_SHA256`` before touching it, so a
    tampered ``vpk.dll`` dropped next to the exe is refused at pack time.
    Returns the generated module path (``None`` when no vpk.dll is staged,
    which leaves the check disabled / env-overridable)."""
    source = None
    for d in (_REPO / "tooling", _REPO / "target" / "release"):
        cand = d / "vpk.dll"
        if cand.is_file():
            source = cand
            break
    if source is None:
        print("PytoPyx gui: no vpk.dll to hash; packer integrity check off",
              file=sys.stderr)
        return None
    module = _REPO / "gui" / "_pytopyx_dll_hashes.py"
    module.write_text(
        "_VPK_DLL_SHA256 = %r\n" % _sha256_file(source), encoding="utf-8")
    print(f"PytoPyx gui: baked vpk.dll SHA-256 ({source}) -> {module}")
    return module


def main() -> int:
    available = discover_compilers()
    if not available:
        print(f"error: {NO_COMPILER_MESSAGE}", file=sys.stderr)
        return 2
    compiler = find_compiler("gcc") or available[0]
    entry = _REPO / "gui" / "entry.py"
    deps = _REPO / "gui" / "_deps.py"
    hash_module = _bake_vpk_hash()
    code_hashes_path = write_code_hashes(
        _REPO / "src" / "pytopyx" / "_code_hashes.py")
    print(f"PytoPyx gui: baked implementation hashes -> {code_hashes_path}")
    sources = [str(entry), str(deps)]
    if hash_module is not None:
        sources.append(str(hash_module))
    out = _REPO / "dist-gui"
    out.mkdir(parents=True, exist_ok=True)
    # Libraries of an earlier build may no longer be wanted.
    shutil.rmtree(out / "_libs", ignore_errors=True)
    build_embed(
        sources=sources,
        out_dir=str(out),
        compiler=compiler,
        windowed=True,
        exe_name="pytopyx-gui",
        standalone=False,  # stages its own Lib/ and uses the user's packages
        skip_libs=_unwanted_packages(),
        project_roots=[str(_REPO / "src"), str(_REPO / "gui")],
    )
    _copy_native(out)
    _stage_devkit(out)
    _stage_stdlib(out)
    _stage_vpk_tools(out)
    _stage_docs(out)
    _stage_inno(out)
    print(f"PytoPyx gui: built {out / 'pytopyx-gui.exe'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())