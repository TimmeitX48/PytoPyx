"""Native (C-extension / DLL) dependency shipping for ``build_embed``.

Pure-Python C extensions (``.pyd``/``.so``) are usually thin wrappers around
one or more shared libraries (``.dll`` on Windows).  To run standalone, every
non-system DLL a ``.pyd`` (transitively) imports must sit next to it.

Resolution strategy:

* If the optional ``pefile`` package is available we parse each binary's PE
  import table (``DIRECTORY_ENTRY_IMPORT``) and ship every non-system DLL it
  needs, resolving each name to a real path on disk and recursing.
* Without ``pefile`` we fall back to copying the package's native library
  directory (``.libs`` / ``bin`` next to the package) wholesale, plus any
  same-directory DLL whose name relates to the extension (so the stdlib
  ``DLLs`` dir is not swept wholesale -- sibling ``.pyd`` modules and
  unrelated DLLs are skipped).

System DLLs (``kernel32``, ``api-ms-win-*``, ``ucrtbase``, ``msvcrt``, ...)
are always filtered out -- Windows guarantees they exist.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Set

from .compilers.toolkit import _ccache_get, _ccache_key, _ccache_put

# System / OS-provided DLLs that must not be copied (Windows owns them).
_SYSTEM_DLL_PREFIXES = (
    "api-ms-win-",
    "ext-ms-win-",
)
_SYSTEM_DLL_NAMES = {
    "advapi32.dll",
    "bcrypt.dll",
    "combase.dll",
    "crypt32.dll",
    "gdi32.dll",
    "kernel32.dll",
    "kernelbase.dll",
    "msvcrt.dll",
    "normaliz.dll",
    "ntdll.dll",
    "ole32.dll",
    "oleaut32.dll",
    "powrprof.dll",
    "psapi.dll",
    "secur32.dll",
    "shell32.dll",
    "shlwapi.dll",
    "user32.dll",
    "uuid.dll",
    "version.dll",
    "winmm.dll",
    "ws2_32.dll",
    "ucrtbase.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll",
}

# Who logs?  A plain callable (default: silent).  build_embed wires this to its
# own .log writer.
Logger = Callable[[str], None]


def _noop(_msg: str) -> None:
    pass


def _interpreter_dll_names() -> Set[str]:
    """Names of the CPython interpreter DLLs the running embed interpreter
    links into every extension (``python312.dll``, debug ``python312t.dll``
    and the stable-ABI ``python3.dll``).  ``build_embed`` already places the
    real interpreter next to the app executable, so per-extension copies in
    ``_libs`` would just waste ~7 MB each."""
    ver = sys.version_info
    names = {f"python{ver.major}{ver.minor}.dll", "python3.dll"}
    if getattr(ver, "releaselevel", "") == "debug":
        names.add(f"python{ver.major}{ver.minor}t.dll")
    return names


def is_system_dll(name: str) -> bool:
    """True for OS-provided DLLs that must never be shipped with the app."""
    low = name.lower()
    if low in _SYSTEM_DLL_NAMES:
        return True
    if low.startswith(_SYSTEM_DLL_PREFIXES):
        return True
    return low in _interpreter_dll_names()


def pefile_available() -> bool:
    """True if the optional ``pefile`` package can be imported."""
    try:
        import pefile  # noqa: F401

        return True
    except Exception:
        return False


def _imports_pefile(binary: Path) -> "Optional[list[str]]":
    """Read the PE import table of *binary*, reusing a cached result.

    Returns a list of imported DLL names, or ``None`` when the file has no
    PE imports (e.g. a non-PE binary or a failure to parse).  The cache is
    keyed on ``(path, size, mtime)`` so a warm build never re-parses a
    binary that has not changed on disk (parsing ~260 PE files costs seconds
    per key).  System temp --- see :func:`pytopyx.compilers.toolkit._ccache_*`."""
    try:
        import pefile  # noqa: F401
    except Exception:
        return None
    try:
        st = binary.stat()
    except OSError:
        return None
    key = _ccache_key(
        "peimports",
        os.path.normcase(str(binary.resolve())),
        str(st.st_size),
        str(st.st_mtime_ns),
    )
    cached = _ccache_get("nat", key)
    if cached is not None:
        try:
            return json.loads(cached.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass  # corrupt entry -> treat as a miss
    names = _parse_pe_imports(binary)
    _put_peimports(key, names)
    return names


def _put_peimports(key: str, names: "Optional[list[str]]") -> None:
    """Store *names* under the ``nat`` cache kind, atomically."""
    import tempfile

    fd, tmp = tempfile.mkstemp(prefix="pytopyx-peimports-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(names, f)
        _ccache_put("nat", key, Path(tmp))
    finally:
        try:
            Path(tmp).unlink(missing_ok=True)
        except OSError:
            pass


def _parse_pe_imports(binary: Path) -> "Optional[list[str]]":
    """Parse the PE import table of *binary* without the cache layer."""
    try:
        import pefile
    except Exception:
        return None
    try:
        pe = pefile.PE(str(binary), fast_load=True)
        try:
            pe.parse_data_directories(directories=[
                pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]
            ])
        except Exception:
            return []
        names: List[str] = []
        for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
            dll = entry.dll
            if dll:
                names.append(dll.decode("utf-8", "replace"))
        return names
    except Exception:
        return None
    finally:
        try:
            pe.close()  # type: ignore[name-defined]
        except Exception:
            pass


def _package_native_dirs(pyd: Path) -> List[Path]:
    """Candidate directories that usually hold a package's companion DLLs:
    the ``.libs`` / ``bin`` directories next to the extension, and the
    extension directory itself."""
    dirs: List[Path] = []
    parent = pyd.parent
    for name in (".libs", "_libs", "bin", "libs"):
        d = parent / name
        if d.is_dir():
            dirs.append(d)
    dirs.append(parent)
    return dirs


def _platform_search_dirs(
    pyd: Path,
    base_prefix: "Path | str | None" = None,
) -> List[Path]:
    """Ordered search directories for resolving imported DLLs to disk."""
    dirs: List[Path] = []
    parent = pyd.parent
    for d in _package_native_dirs(pyd):
        if d.is_dir() and d not in dirs:
            dirs.append(d)

    base = Path(base_prefix) if base_prefix else Path(sys.base_prefix)
    for sub in ("DLLs", "Library", "Lib"):
        cand = base / sub
        if cand.is_dir() and cand not in dirs:
            dirs.append(cand)
    bin_dir = base / "Library" / "bin"
    if bin_dir.is_dir() and bin_dir not in dirs:
        dirs.append(bin_dir)

    for p in os.environ.get("PATH", "").split(os.pathsep):
        if p:
            cand = Path(p)
            if cand.is_dir() and cand not in dirs:
                dirs.append(cand)
    return dirs


def resolve_dll(name: str, search_dirs: "Sequence[Path]") -> "Optional[Path]":
    """Resolve an imported *name* to a real file on disk."""
    for d in search_dirs:
        cand = d / name
        if cand.is_file():
            return cand
    return None


def _native_dependencies(
    binary: Path,
    search_dirs: "Sequence[Path]",
    use_pefile: bool,
    log: Logger,
) -> "list[Path]":
    """Transitively collect the non-system DLLs *binary* imports, resolving
    each to disk.  In fallback mode returns an empty list (caller copies the
    package's native dir wholesale)."""
    if not use_pefile:
        return []
    deps: List[Path] = []
    seen_root: Set[str] = set()
    seen_dll: Set[str] = set()

    pending = [binary]
    while pending:
        cur = pending.pop(0)
        root_key = os.path.normcase(str(cur))
        if root_key in seen_root:
            continue
        seen_root.add(root_key)
        for imp in _imports_pefile(cur) or []:
            base = os.path.basename(imp)
            if not base.lower().endswith(".dll"):
                continue
            if is_system_dll(base):
                continue
            key = base.lower()
            if key in seen_dll:
                continue
            seen_dll.add(key)
            src = resolve_dll(base, search_dirs)
            if src is None:
                log(f"  dependency not found on disk: {base}")
                continue
            if _resolves_to_windows_system(src):
                continue
            deps.append(src)
            pending.append(src)
    return deps


def _resolves_to_windows_system(src: Path) -> bool:
    """True when *src* is a Windows OS-provided DLL resolved from the OS
    directory (``System32`` / ``SysWOW64``).  Windows guarantees these exist,
    and shipping copies bloats the bundle (e.g. ``SETUPAPI.dll``, ``win32u.dll``,
    ``IMM32.dll`` imported by SDL/OpenGL)."""
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        return False
    root = os.path.normcase(os.path.abspath(system_root))
    path = os.path.normcase(os.path.abspath(str(src)))
    if not path.startswith(root + os.sep):
        return False
    rest = path[len(root) + 1 :]
    return rest.startswith("system32" + os.sep) or rest.startswith(
        "syswow64" + os.sep
    )


def collect(
    binary: Path,
    base_prefix: "Path | str | None" = None,
    log: Logger = _noop,
) -> "list[Path]":
    """Return every non-system DLL that *binary* (transitively) depends on,
    resolved to its source path for copying."""
    search = _platform_search_dirs(binary, base_prefix)
    return _native_dependencies(binary, search, pefile_available(), log)


def copy_with_dependencies(
    libs_dir: Path,
    name: str,
    binpath: Path,
    base_prefix: "Path | str | None" = None,
    log: Logger = _noop,
) -> bool:
    """Copy a C-extension into *libs_dir* preserving its dotted layout, then
    ship its native DLL dependencies.  Returns True when every dependency was
    resolved/placed (or none existed)."""
    parts = name.split(".")
    dest_dir = libs_dir.joinpath(*parts[:-1]) if len(parts) > 1 else libs_dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    # Under its own name: the package's data is copied as well, and a second
    # name would mean a second copy of the file.
    same = binpath.name.split(".")[0] == parts[-1]
    dest = dest_dir / (binpath.name if same else parts[-1] + binpath.suffix)
    shutil.copy2(binpath, dest)

    if pefile_available():
        deps = collect(binpath, base_prefix, log)
        for src in deps:
            shutil.copy2(src, dest.parent / src.name)
        log(
            f"  {name}: traced {len(deps)} native DLL(s)"
            + (" (no imports)" if not deps else "")
        )
        return True

    # Fallback: no pefile -- copy the package's native library directory
    # wholesale so companion DLLs are present even if we cannot trace them.
    copied = _copy_package_native_dir(dest.parent, binpath)
    log(
        "  pefile not installed; fell back to copying package native dir"
        if copied
        else "  pefile not installed and no package native dir found"
    )
    return True


def _copy_package_native_dir(dest_dir: Path, pyd: Path) -> bool:
    """Copy companion native binaries next to the copied extension.

    ``.libs``/``bin``/``libs`` subdirectories (which are declared by the
    package itself and hold its own DLLs) are copied wholesale.  The
    extension's own directory may contain *unrelated* siblings (e.g. every
    stdlib C extension lives in CPython's ``DLLs`` dir), so there only DLLs
    whose basename relates to the extension are copied and sibling ``.pyd``
    modules are never copied (they are separate modules, not DLL deps).

    Returns True if anything was copied.
    """
    n = 0
    module = pyd.stem
    for native_dir in _package_native_dirs(pyd):
        dedicated = native_dir.name in (".libs", "_libs", "bin", "libs")
        for f in native_dir.iterdir():
            if not f.is_file():
                continue
            if f.suffix.lower() not in (".dll", ".so", ".dylib"):
                continue
            if not dedicated and not _dll_relates_to_module(f.stem, module):
                continue
            base = dest_dir / f.name
            if not base.exists():
                shutil.copy2(f, base)
                n += 1
    return n > 0


def _dll_relates_to_module(dll_stem: str, module: str) -> bool:
    """True when a DLL name plausibly belongs to *module*, matching the shared
    stem either direction (``_sqlite3`` <-> ``sqlite3.dll``, ``_ssl`` <->
    ``libssl-3.dll``) after dropping a trailing version like ``-3``/``1``, or
    when the DLL matches a known companion hint for that module (e.g.
    ``_hashlib`` needs ``libcrypto``)."""
    dll = _strip_dll_version(dll_stem.lower())
    mod = module.lower()
    if not dll:
        return False
    if dll in mod or mod in dll:
        return True
    return any([hint in dll for hint in _COMPANION_DLL_HINTS.get(module, ())])


def _strip_dll_version(stem: str) -> str:
    stem = stem.rstrip("0123456789")
    if stem.endswith("-"):
        stem = stem[:-1]
    return stem


# Companion DLLs that do not share a name with the extension module but are
# still linked by it (stable Windows CPython pairings), used by the no-pefile
# fallback to avoid sweeping unrelated DLLs from the stdlib DLLs directory.
_COMPANION_DLL_HINTS = {
    "_ssl": ("libssl", "libcrypto"),
    "_hashlib": ("libcrypto",),
    "_decimal": ("libmpdec",),
    "_ctypes": ("libffi",),
    "_bz2": ("libbz2",),
    "_lzma": ("liblzma",),
    "_tkinter": ("tcl", "tk"),
    "_sqlite3": ("sqlite3",),
}
