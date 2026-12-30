from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import List, Optional
from ..proc import run_tool



"""Locate a C compiler (MinGW-w64 gcc or MSVC cl) on the machine, describe
the owning Python installation, and provide source-naming helpers shared by
the .pyd and the embedded-app build paths."""

MACOS = sys.platform == "darwin"
UNIX = MACOS or sys.platform.startswith("linux")

# What Python calls an extension module on this system.
MODULE_SUFFIX = (sysconfig.get_config_var("EXT_SUFFIX") or ".so") if UNIX else ".pyd"


class CompilerError(RuntimeError):
    """Raised when no compiler can be found, or a build step fails."""
@dataclass(frozen=True)
class Compiler:
    """A discovered C compiler usable for building CPython extensions."""

    kind: str  # "gcc" (MinGW-w64; gcc or clang elsewhere) or "cl" (MSVC)
    name: str
    cc: Path
@dataclass(frozen=True)
class PythonEnv:
    """Layout of the Python installation that owns the running interpreter."""

    base: Path
    include_dir: Path
    libs_dir: Path
    dll: Optional[Path]
    pyname: str  # e.g. "python312"

    @classmethod
    def detect(cls) -> "PythonEnv":
        base = Path(sys.base_prefix)
        major, minor = sys.version_info[:2]
        pyname = f"python{major}{minor}"
        dll = base / f"{pyname}.dll"
        include_dir = Path(sysconfig.get_path("include")) if UNIX else base / "include"
        libs_dir = base / "libs"
        # A self-hosted app (pytopyx.exe standing next to python312.dll) has a
        # bogus ``sys.base_prefix`` whenever getpath cannot locate a real
        # prefix around the DLL (it falls back to an unrelated path such as the
        # launcher's working directory).  Whenever the compiler toolchain
        # (headers + import libraries) is shipped alongside the executable,
        # prefer it; otherwise fall back to the detected base so the plain
        # python -m pytopyx flow keeps working.
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "include" / "Python.h").is_file():
            include_dir = exe_dir / "include"
        if _has_python_import_lib(exe_dir / "libs", pyname):
            libs_dir = exe_dir / "libs"
        if (exe_dir / f"{pyname}.dll").is_file():
            dll = exe_dir / f"{pyname}.dll"
        return cls(
            base=base,
            include_dir=include_dir,
            libs_dir=libs_dir,
            dll=dll if dll.exists() else None,
            pyname=pyname,
        )


def _has_python_import_lib(libs_dir: Path, pyname: str) -> bool:
    """True when *libs_dir* holds an import library for *pyname* usable by
    either linker: MinGW expects ``lib<pyname>.a``, MSVC ``<pyname>.lib``."""
    if not libs_dir.is_dir():
        return False
    return (libs_dir / f"lib{pyname}.a").is_file() or (
        libs_dir / f"{pyname}.lib"
    ).is_file()
_TRAILING_SUFFIXES = (".bak", ".orig", "~")
_SOURCE_SUFFIXES = (".pyx", ".py")
def _strip_trailing(source: Path) -> str:
    """Lowercased basename without backup/editor suffixes (``a.py.bak`` -> ``a.py``)."""
    name = source.name.lower()
    while any(name.endswith(s) for s in _TRAILING_SUFFIXES):
        for suffix in _TRAILING_SUFFIXES:
            if name.endswith(suffix):
                name = name[: -len(suffix)]
                break
    return name
def module_stem(source: Path) -> str:
    """Module name the source would import as.

    ``main.py``, ``main.pyx`` and a backup ``main.py.bak`` all map to the
    module name ``main``.  Used so that translating a backup (or otherwise
    non-standard) extension still produces importable ``.pyx`` / ``.pyd``
    filenames instead of ``main.py.pyx`` / ``main.py.pyd``.
    """
    name = _strip_trailing(source)
    for suffix in _SOURCE_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name
def source_kind(source: Path) -> Optional[str]:
    """Effective source flavour: ``"py"``, ``"pyx"``, or ``None`` when unknown.

    Trailing backup suffixes (``.bak``, ``.orig``, ``~``) are ignored, so
    ``main.py.bak`` is classified as Python source.
    """
    name = _strip_trailing(source)
    for suffix in _SOURCE_SUFFIXES:
        if name.endswith(suffix):
            return suffix[1:]
    return None
W64DEVKIT_URL = "https://github.com/skeeto/w64devkit/releases/latest"

NO_COMPILER_MESSAGE = (
    "no C compiler found, and PytoPyx needs one to build .exe and .pyd files.\n"
    "Download w64devkit (free, no installation; pick the x64 file):\n"
    f"  {W64DEVKIT_URL}\n"
    "and unpack it to C:\\w64devkit -- it is found there automatically.\n"
    "Visual Studio Build Tools (C++ workload) work too. For a compiler in "
    "another folder pass --compiler PATH or set PYTOPYX_CC."
)
if MACOS:
    NO_COMPILER_MESSAGE = (
        "no C compiler found, and PytoPyx needs one to build modules.\n"
        "Install the command line tools of Xcode: xcode-select --install\n"
        "For another compiler pass --compiler PATH or set PYTOPYX_CC."
    )
elif UNIX:
    NO_COMPILER_MESSAGE = (
        "no C compiler found, and PytoPyx needs one to build modules.\n"
        "Install gcc from the packages of your system, together with the headers "
        "of Python\n(on Debian and Ubuntu: apt install gcc python3-dev). For a "
        "compiler in another\nfolder pass --compiler PATH or set PYTOPYX_CC."
    )


def _gcc_install_dirs() -> List[Path]:
    """``bin`` folders where the usual MinGW-w64 distributions end up."""
    env = os.environ
    dirs: List[Path] = []
    drives = [Path(f"{letter}:\\") for letter in "CDEFG"]
    for drive in drives:
        if not drive.is_dir():
            continue
        dirs += [
            drive / "w64devkit" / "bin",
            drive / "mingw64" / "bin",
            drive / "msys64" / "ucrt64" / "bin",
            drive / "msys64" / "mingw64" / "bin",
            drive / "TDM-GCC-64" / "bin",
            drive / "tools" / "w64devkit" / "bin",
        ]
        dirs += sorted((drive / "Qt" / "Tools").glob("mingw*_64/bin"), reverse=True)
    for var in ("ProgramFiles", "ProgramFiles(x86)"):
        if env.get(var):
            root = Path(env[var])
            dirs += [root / "w64devkit" / "bin", root / "mingw64" / "bin",
                     root / "CodeBlocks" / "MinGW" / "bin"]
            dirs += root.glob("mingw-w64/*/mingw64/bin")
    if env.get("ProgramData"):  # Chocolatey
        dirs.append(Path(env["ProgramData"]) / "mingw64" / "mingw64" / "bin")
    if env.get("USERPROFILE"):
        home = Path(env["USERPROFILE"])
        dirs += [home / "w64devkit" / "bin",
                 home / "Downloads" / "w64devkit" / "bin",
                 home / "Desktop" / "w64devkit" / "bin"]
        for app in ("w64devkit", "mingw", "gcc", "mingw-winlibs"):  # Scoop
            dirs.append(home / "scoop" / "apps" / app / "current" / "bin")
    if env.get("LOCALAPPDATA"):  # winget
        packages = Path(env["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Packages"
        dirs += packages.glob("*/mingw64/bin")
        dirs += packages.glob("*/w64devkit/bin")
    return dirs


_VSWHERE = Path(
    r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe"
)
def _gcc_is_usable(gcc_exe: Path) -> bool:
    """True when *gcc_exe* sits next to the rest of its toolchain.

    ``gcc.exe`` alone cannot compile: it spawns ``cc1`` (and later ``as``,
    ``ld``) from relative companion dirs, so a bare copy shipped alongside an
    app fails with ``cannot execute 'cc1': CreateProcess``.  Accept layouts
    where the internal C compiler lives beside gcc (single-folder MinGW),
    where ``binutils`` (``as``/``ld``) are present, or where ``libexec/`` /
    ``lib/`` hold ``cc1`` (w64devkit)."""
    bin_dir = gcc_exe.parent
    if (bin_dir / "cc1.exe").is_file():
        return True
    if (bin_dir / "as.exe").is_file() and (bin_dir / "ld.exe").is_file():
        return True
    for sibling in ("libexec", "lib"):
        root = bin_dir.parent / sibling
        if root.is_dir():
            try:
                if any(p.name == "cc1.exe" for p in root.rglob("cc1.exe")):
                    return True
            except OSError:
                continue
    return False


@lru_cache(maxsize=None)
def _gcc_info(gcc_exe: Path) -> "tuple[str, str]":
    """(target, version) reported by *gcc_exe*, empty strings on failure."""
    out = []
    for flag in ("-dumpmachine", "-dumpfullversion"):
        try:
            run = run_tool([str(gcc_exe), flag], timeout=15)
        except (OSError, subprocess.SubprocessError):
            return "", ""
        out.append(run.stdout.strip() if run.returncode == 0 else "")
    return out[0], out[1]


def _targets_win64(gcc_exe: Path) -> bool:
    """False for 32-bit, Cygwin and MSYS compilers, which cannot build
    against the 64-bit CPython DLL."""
    target = _gcc_info(gcc_exe)[0]
    return target.startswith("x86_64") and "mingw" in target


def _scan_gcc_candidates() -> List[Path]:
    found: List[Path] = []
    exe_dir = Path(sys.executable).resolve().parent
    dirs = [exe_dir / "tooling", exe_dir / "w64devkit" / "bin", exe_dir]
    dirs += [Path(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    dirs += _gcc_install_dirs()
    for directory in dirs:
        exe = directory / "gcc.exe"
        if exe in found:
            continue
        try:
            usable = exe.is_file() and _gcc_is_usable(exe)
        except OSError:  # e.g. a PATH entry without access rights
            continue
        if usable and _targets_win64(exe):
            found.append(exe)
    return found
def _scan_unix_candidates() -> List[Path]:
    found = (shutil.which(name) for name in ("gcc", "cc", "clang"))
    # /usr/bin of macOS has stubs that work only once Xcode is installed.
    return [Path(cc) for cc in found if cc and (not MACOS or _gcc_info(Path(cc))[0])]
def _scan_msvc_cl_candidates() -> List[Path]:
    found: List[Path] = []
    try:
        result = run_tool(
            [
                str(_VSWHERE),
                "-latest",
                "-products",
                "*",
                "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                "-property",
                "installationPath",
            ],
            timeout=30,
        )
    except FileNotFoundError:
        return found
    except Exception:
        return found
    for line in result.stdout.splitlines():
        install = Path(line.strip())
        for cl in (install / "VC" / "Tools" / "MSVC").glob(
            "*/bin/Hostx64/x64/cl.exe"
        ):
            found.append(cl)
    return found
def compiler_from_path(path: "str | Path") -> Compiler:
    """Describe a compiler the user pointed at.

    A folder (``C:\\w64devkit``) works as well as the executable itself."""
    cc = Path(path)
    if cc.is_dir():
        names = ("bin/gcc.exe", "gcc.exe", "cl.exe")
        if UNIX:
            names = ("bin/gcc", "gcc", "bin/clang", "clang")
        for cand in (cc / name for name in names):
            if cand.is_file():
                cc = cand
                break
        else:
            raise CompilerError(f"no gcc.exe or cl.exe in {cc}" if not UNIX
                                else f"no gcc or clang in {cc}")
    if UNIX:
        return Compiler("gcc", "explicit compiler (gcc)", cc)
    kind = "gcc" if "gcc" in cc.stem or cc.stem.startswith("x86_64") else "cl"
    return Compiler(kind, f"explicit compiler ({kind})", cc)


def discover_compilers() -> List[Compiler]:
    """Return every usable C compiler found on this machine.

    ``PYTOPYX_CC`` comes first, then gcc (next to the exe, ``PATH``, usual
    install folders), then MSVC.  On Linux and macOS: gcc, cc and
    clang on ``PATH``."""
    seen = set()
    compilers: List[Compiler] = []

    def add(compiler: Compiler) -> None:
        key = os.path.normcase(str(compiler.cc.resolve()))
        if key not in seen:
            seen.add(key)
            compilers.append(compiler)

    explicit = os.environ.get("PYTOPYX_CC")
    if explicit and Path(explicit).exists():
        try:
            add(compiler_from_path(explicit))
        except CompilerError:
            pass
    if UNIX:
        for cc in _scan_unix_candidates():
            add(Compiler("gcc", f"{cc.name} {_gcc_info(cc)[1]}".rstrip(), cc))
        return compilers
    for cc in _scan_gcc_candidates():
        version = _gcc_info(cc)[1]
        add(Compiler("gcc", f"MinGW-w64 gcc {version}".rstrip(), cc))
    for cc in _scan_msvc_cl_candidates():
        add(Compiler("cl", "MSVC cl.exe", cc))
    return compilers


def find_compiler(prefer: str = "gcc") -> Optional[Compiler]:
    """Pick a suitable compiler, preferring *prefer* ('gcc' or 'cl')."""
    compilers = discover_compilers()
    if os.environ.get("PYTOPYX_CC") and compilers:
        return compilers[0]
    if prefer == "msvc":
        prefer = "cl"
    for c in compilers:
        if c.kind == prefer:
            return c
    return compilers[0] if compilers else None
def get_cython_version() -> "tuple[int, ...] | None":
    """Return Cython version as a tuple, e.g. ``(3, 1, 0)``, or ``None``."""
    try:
        result = run_tool(
            [sys.executable, "-m", "cython", "--version"],
            timeout=30,
        )
        # Cython prints "Cython version 3.1.0" on stderr.
        line = (result.stdout or result.stderr).strip()
        for token in line.split():
            if token[0].isdigit():
                return tuple(int(p) for p in token.split("."))
        return None
    except Exception:
        return None
