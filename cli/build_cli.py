"""Embed-build the PytoPyx command-line compiler into ``pytopyx.exe``
(dogfood CLI).

Mirrors ``gui/build_gui.py``: stages the CPython dev-kit (headers + import
lib) and the GPAK native helpers into ``dist-ptp\\``, bakes the ``vpk.dll``
SHA-256 as an embedded constant (``_pytopyx_dll_hashes``) so ``pack._load_vpk``
refuses tampered packers, and compiles the CLI's subprocess ``-m`` passthrough
(``entry.py``) into a native console executable.
"""

import os
import shutil
import sys
import time
from importlib import metadata
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO / "cli"))

from pytopyx.compilers.discovery import PythonEnv  # noqa: E402
from pytopyx.compilers.embed.build import build_embed  # noqa: E402
from pytopyx.compilers.embed.cache import write_code_hashes  # noqa: E402
from pytopyx.compilers.embed.inno import _stage_inno  # noqa: E402
from pytopyx.compilers.embed.pack import _sha256_file  # noqa: E402
from pytopyx.compilers.embed.runtime import ship_tcl  # noqa: E402
from pytopyx.depgraph import DependencyGraph  # noqa: E402

# Third-party packages the CLI needs at run time (see ``_deps.py``).  Anything
# else the import scan finds is an optional import of these packages that
# happens to be installed on the build machine.
_WANTED = {"cython", "pyximport", "pygments", "pefile", "ordlookup", "peutils"}

# Stdlib parts no user project needs.
_LIB_SKIP = {"site-packages", "test", "idlelib", "turtledemo", "ensurepip"}


def _unwanted_packages() -> "list[str]":
    """Top-level names installed on this machine that must not be shipped."""
    names = set()
    for base in DependencyGraph()._default_sys_dirs():
        if base.name != "site-packages" or not base.is_dir():
            continue
        for entry in base.iterdir():
            name = entry.name.split(".")[0]
            if (entry.is_dir() or entry.suffix in (".py", ".pyd")) \
                    and name.isidentifier() and name.lower() not in _WANTED:
                names.add(name)
    return sorted(names)


def _stage_docs(out_dir: Path) -> None:
    """Ship the READMEs and the licenses of everything in the bundle."""
    for name in ("LICENSE", "README.md", "README_ru.md"):
        shutil.copy2(_REPO / name, out_dir / name)
    dst = out_dir / "licenses"
    shutil.rmtree(dst, ignore_errors=True)
    dst.mkdir()
    shutil.copy2(Path(sys.base_prefix) / "LICENSE.txt", dst / "Python.txt")
    shutil.copy2(_REPO / "tooling" / "inno" / "license.txt",
                 dst / "Inno Setup.txt")
    # The Cython wheel carries no license text, so the repo keeps a copy.
    shutil.copy2(_REPO / "cli" / "licenses" / "Cython.txt", dst / "Cython.txt")
    for dist in ("Pygments", "pefile"):
        found = [f for f in metadata.files(dist) or ()
                 if f.name.upper().startswith(("LICENSE", "COPYING"))]
        for f in found:
            shutil.copy2(f.locate(), dst / f"{dist}.txt")
        if not found:
            print(f"PytoPyx cli: warning: no license file for {dist}",
                  file=sys.stderr)


def _dir_signature(path: Path) -> "tuple | None":
    """Cheap fingerprint of a file tree (rel name + size + mtime per file), so
    ``_stage_devkit`` can skip re-copying the unchanged ~50MB CPython headers
    on a warm rebuild.  mtime/size are enough to notice any change the copytree
    itself would make; re-copying conservatively on a touched file is fine."""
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
    """Copy *src* onto *dst* resiliently (real-time AV backoff)."""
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


def _stage_devkit(out_dir: Path) -> None:
    """Ship the CPython headers + import lib next to the exe (self-hosting)."""
    base = Path(sys.base_prefix)
    pyver = f"python{sys.version_info.major}{sys.version_info.minor}"

    include = out_dir / "include"
    if (base / "include" / "Python.h").is_file():
        if _dir_signature(base / "include") == _dir_signature(include):
            print("PytoPyx cli: include/ unchanged; skipping header copy")
        else:
            shutil.rmtree(include, ignore_errors=True)
            shutil.copytree(base / "include", include)
            print(f"PytoPyx cli: staged CPython headers ({base / 'include'}) -> include")
    else:
        print("PytoPyx cli: no Python.h in base; self-hosting headers not staged",
              file=sys.stderr)

    libs_dir = out_dir / "libs"
    shutil.rmtree(libs_dir, ignore_errors=True)
    staged = False
    for cand in (base / "libs" / f"{pyver}.lib",
                 base / "libs" / f"lib{pyver}.a"):
        if cand.is_file():
            libs_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cand, libs_dir / cand.name)
            print(f"PytoPyx cli: staged import lib ({cand.name}) -> libs")
            staged = True
    if not staged:
        print("PytoPyx cli: no import lib in base Python; gcc will need "
              "gendef/dlltool at build time", file=sys.stderr)


def _stage_stdlib(out_dir: Path) -> None:
    """Ship the CPython pure-Python stdlib + extension DLLs next to the exe.

    The embedded interpreter's ``getpath`` discovers ``Lib``/``DLLs`` through
    the DLL home, so the bundled ``pytopyx.exe`` can resolve stdlib modules
    (``unicodedata``, ``_ssl``, ...) when it auto-collects a project's
    dependencies.  ``site-packages`` is deliberately excluded -- third-party
    libraries flow through the libs/autodownload machinery instead.
    """
    base = Path(sys.base_prefix)
    for rel in ("Lib", "DLLs"):
        src = base / rel
        dst = out_dir / rel
        if not src.is_dir():
            print(f"PytoPyx cli: no {rel} in base Python; skipping",
                  file=sys.stderr)
            continue
        shutil.rmtree(dst, ignore_errors=True)

        def ignore(folder, names, top=str(src)):
            skip = _LIB_SKIP if folder == top else ()
            return [n for n in names if n in skip or n == "__pycache__"]

        shutil.copytree(src, dst, ignore=ignore)
        print(f"PytoPyx cli: staged {rel} ({src}) -> {rel}")

    # Copied into the tkinter programs that users build.
    shutil.rmtree(out_dir / "tcl", ignore_errors=True)
    if not ship_tcl(out_dir, PythonEnv.detect()):
        raise SystemExit("error: no tcl folder in base Python")


def _stage_vpk_tools(out_dir: Path) -> None:
    """Ship the GPAK native helpers next to the CLI exe."""
    tools = out_dir / "tooling"
    for name in ("vpk.dll", "unvpk.dll", "assetsrv.dll"):
        source = None
        for d in (_REPO / "tooling", _REPO / "target" / "release"):
            cand = d / name
            if cand.is_file():
                source = cand
                break
        if source is None:
            print(f"PytoPyx cli: warning: {name} not found; see gui/build_gui.py",
                  file=sys.stderr)
            continue
        tools.mkdir(parents=True, exist_ok=True)
        _copy_staged(source, tools / name)
        print(f"PytoPyx cli: staged {name} ({source}) -> tooling")


def _bake_vpk_hash() -> "Path | None":
    """Freeze the ship-ready ``vpk.dll`` SHA-256 as an embedded constant."""
    source = None
    for d in (_REPO / "tooling", _REPO / "target" / "release"):
        cand = d / "vpk.dll"
        if cand.is_file():
            source = cand
            break
    if source is None:
        print("PytoPyx cli: no vpk.dll to hash; packer integrity check off",
              file=sys.stderr)
        return None
    module = _REPO / "cli" / "_pytopyx_dll_hashes.py"
    module.write_text(
        "_VPK_DLL_SHA256 = %r\n" % _sha256_file(source), encoding="utf-8")
    print(f"PytoPyx cli: baked vpk.dll SHA-256 ({source}) -> {module}")
    return module


def main() -> int:
    entry = _REPO / "cli" / "entry.py"
    deps = _REPO / "cli" / "_deps.py"
    hash_module = _bake_vpk_hash()
    code_hashes_path = write_code_hashes(
        _REPO / "src" / "pytopyx" / "_code_hashes.py")
    print(f"PytoPyx cli: baked implementation hashes -> {code_hashes_path}")
    sources = [str(_REPO / "src" / "pytopyx" / "cli.py"),
               str(entry), str(deps)]
    if hash_module is not None:
        sources.append(str(hash_module))

    out = _REPO / "dist-ptp"
    out.mkdir(parents=True, exist_ok=True)

    # Leftovers of an earlier build would be shipped along with the new files.
    shutil.rmtree(out / "_libs", ignore_errors=True)

    t0 = time.time()
    exe = build_embed(
        sources=sources,
        out_dir=str(out),
        main_module="entry",
        exe_name="pytopyx",
        mode="dir",
        windowed=False,
        auto=True,
        standalone=False,  # stages its own Lib/ and uses the user's packages
        skip_libs=_unwanted_packages(),
        project_roots=[str(_REPO / "src"), str(_REPO / "cli")],
    )
    _stage_devkit(out)
    _stage_stdlib(out)
    _stage_vpk_tools(out)
    _stage_inno(out)
    _stage_docs(out)
    print(f"BUILD_SEC={time.time() - t0:.1f} EXE={exe}")
    return 0


if __name__ == "__main__":
    sys.exit(main())