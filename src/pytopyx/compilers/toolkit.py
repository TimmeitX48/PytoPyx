from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable, Iterator, List, Optional

from .discovery import Compiler, CompilerError, PythonEnv
from ..proc import run_tool



"""Shared low-level build helpers used by both the .pyd and the embedded-
app build paths: temp-dir management, Cython ``cythonize``, the cached
MinGW import-library builder, pxd dependency writing, and vcvarsall
discovery.  This module has no dependencies on the other build modules,
so the higher layers can import it without creating cycles."""

@contextmanager
def _work_dir(prefix: str) -> Iterator[Path]:
    """Create a temporary working directory that is removed when the caller
    finishes (on both success and error), so build runs do not leak folders
    under the system temp directory.

    Stale directories left by killed/interrupted runs with the same *prefix*
    are swept once per process (any folder older than ``_STALE_WORK_AGE_DAYS``),
    so repeated builds do not accumulate leftovers in the system temp."""
    _sweep_stale_work_dirs(prefix)
    work = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        yield work
    finally:
        shutil.rmtree(work, ignore_errors=True)


# Stale build dirs under the system temp are only ever removed when they are
# at least this old, so a long-running build (or a debugger) is never killed
# from under the current process.
_STALE_WORK_AGE_DAYS = 7
_swept_prefixes: "set[str]" = set()


def _stale_work_dirs(prefix: str, older_than_days: int = _STALE_WORK_AGE_DAYS) -> "list[Path]":
    """Return the temp directories matching *prefix* that are older than
    *older_than_days* (stale leftovers of killed/interrupted builds)."""
    stale: "list[Path]" = []
    temp_root = Path(tempfile.gettempdir())
    cutoff = time.time() - older_than_days * 86400
    try:
        for candidate in temp_root.glob(prefix + "*"):
            if not candidate.is_dir():
                continue
            try:
                if older_than_days <= 0 or candidate.stat().st_mtime < cutoff:
                    stale.append(candidate)
            except OSError:
                continue
    except OSError:
        return stale
    return stale


def _sweep_stale_work_dirs(
    prefix: str,
    older_than_days: int = _STALE_WORK_AGE_DAYS,
) -> int:
    """Remove stale temp directories matching *prefix*; once per prefix per
    process.  Returns how many were removed.  Never raises."""
    if prefix in _swept_prefixes:
        return 0
    _swept_prefixes.add(prefix)
    removed = 0
    for stale in _stale_work_dirs(prefix, older_than_days):
        try:
            shutil.rmtree(stale, ignore_errors=True)
            if not stale.exists():
                removed += 1
        except OSError:
            continue
    return removed


def cleanup_temp_dirs(
    *prefixes: str,
    older_than_days: int = _STALE_WORK_AGE_DAYS,
    force: bool = False,
) -> int:
    """Remove stale temp build dirs for *prefixes*.

    Every prefix PytoPyx uses is swept when none are given.  *older_than_days*
    bounds the sweep to leftovers of interrupted runs (safe guard); set it to
    ``0`` (or pass *force* to ignore the age entirely) to delete every match.
    Returns the number of directories removed; never raises."""
    if not prefixes:
        prefixes = ("pytopyx_embed_", "pytopyx_pkg_", "pytopyx-implib-", "pytopyx-cl-")
    removed = 0
    for p in prefixes:
        for stale in _stale_work_dirs(p, older_than_days=older_than_days):
            try:
                shutil.rmtree(stale, ignore_errors=True)
                if not stale.exists():
                    removed += 1
            except OSError:
                continue
        if force:
            for stale in _stale_work_dirs(p, older_than_days=0):
                try:
                    shutil.rmtree(stale, ignore_errors=True)
                    if not stale.exists():
                        removed += 1
                except OSError:
                    continue
    return removed
_CACHE_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "pytopyx"


# ---------------------------------------------------------------------------
# Persistent compile cache (.c and .o).
# ---------------------------------------------------------------------------
# Keyed by SHA-256 over the full set of inputs of each step, so no invalidation
# logic beyond "inputs changed -> different key".  Lives under
# ``%LOCALAPPDATA%\pytopyx\cc\`` (override with PYTOPYX_CCACHE_DIR, handy for
# tests and CI).  A cold build hashes only (~fast); a warm build copies the
# cached artifacts back instead of re-running Cython / the C compiler.
_CCACHE_MAX_AGE_DAYS = 30
_CCACHE_MAX_BYTES = 2**30
_CCACHE_GC_INTERVAL = 86400  # seconds


def _ccache_root() -> Path:
    override = os.environ.get("PYTOPYX_CCACHE_DIR")
    return Path(override) if override else _CACHE_DIR / "cc"


def _ccache_key(*parts: "str | bytes") -> str:
    """SHA-256 of *parts* (strings utf-8 encoded, parts separated NUL)."""
    h = hashlib.sha256()
    for part in parts:
        if isinstance(part, str):
            part = part.encode("utf-8")
        h.update(part)
        h.update(b"\0")
    return h.hexdigest()


def _ccache_get(kind: str, key: str) -> "Optional[Path]":
    """Path of a cached artifact ``<kind>/<key>``, or None on a miss."""
    cached = _ccache_root() / kind / key
    if not cached.is_file():
        return None
    try:
        os.utime(cached)  # the sweep removes what was not used for long
    except OSError:
        pass
    return cached


def _ccache_put(kind: str, key: str, src: Path) -> Path:
    """Store *src* as ``<kind>/<key>`` atomically (safe under parallel
    builds).  Sweeps the cache once a day."""
    kind_dir = _ccache_root() / kind
    kind_dir.mkdir(parents=True, exist_ok=True)
    dest = kind_dir / key
    # Parallel jobs share the process, so include the calling thread id in
    # the scratch name: two workers keying the same artifact would otherwise
    # overwrite each other's tmp and the loser's os.replace fails.
    tmp = kind_dir / f".{key}.tmp{os.getpid()}.{threading.get_ident()}"
    try:
        shutil.copyfile(src, tmp)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    # os.replace is atomic but raises ERROR_ACCESS_DENIED (WinError 5) when the
    # destination is momentarily held by the indexer/AV or a worker putting the
    # same key.  The cache is an optimization: retry with backoff, and on a
    # persistent lock fall back to leaving the artifact at *src* instead of
    # failing the whole build (callers already hold the real output there).
    placed = dest
    for attempt in range(4):
        try:
            os.replace(tmp, dest)
            placed = dest
            break
        except OSError:
            if attempt == 3:
                placed = src
                break
            time.sleep(0.15 * (attempt + 1))
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass
    if _ccache_gc_due():
        _ccache_gc()
    return placed


def _ccache_gc_due() -> bool:
    """True once a day.  The time of the last sweep is that of a file, because
    most builds store only a few entries before their process ends."""
    marker = _ccache_root() / "last-sweep"
    try:
        if time.time() - marker.stat().st_mtime < _CCACHE_GC_INTERVAL:
            return False
    except OSError:
        pass
    try:
        marker.touch()
    except OSError:
        return False
    return True


def _ccache_entries() -> "list[tuple[float, int, Path]]":
    """Time of the last use, size and path of every entry.  ``programs`` is
    left out: these lists of built programs cannot be made again."""
    entries = []
    for kind_dir in _ccache_root().glob("*"):
        if kind_dir.name == "programs" or not kind_dir.is_dir():
            continue
        for entry in kind_dir.iterdir():
            try:
                info = entry.stat()
            except OSError:
                continue
            if entry.is_file():
                entries.append((info.st_mtime, info.st_size, entry))
    return entries


def clean_cache() -> "tuple[int, int]":
    """Delete every cache entry.  Returns how many and their size in bytes."""
    removed = size = 0
    for _, entry_size, entry in _ccache_entries():
        try:
            entry.unlink()
        except OSError:
            continue
        removed += 1
        size += entry_size
    return removed, size


def _ccache_gc(
    max_age_days: int = _CCACHE_MAX_AGE_DAYS, max_bytes: int = _CCACHE_MAX_BYTES
) -> int:
    """Remove entries not used for *max_age_days*, then the ones unused for
    longest until the rest fits into *max_bytes*.  Returns how many were
    removed; never raises."""
    removed = 0
    cutoff = time.time() - max_age_days * 86400
    entries = sorted(_ccache_entries(), key=lambda e: e[0])
    total = sum(size for _, size, _ in entries)
    for used, size, entry in entries:
        if used >= cutoff and total <= max_bytes:
            break
        try:
            entry.unlink()
        except OSError:
            continue
        removed += 1
        total -= size
    return removed


def _pxd_digest(include_dirs: "Iterable[Path | str]" = ()) -> bytes:
    """Digest of every ``.pxd`` file reachable below *include_dirs* (sorted by
    relative path), because Cython may cimport them while generating any
    module's ``.c``.  Empty when there are no pxds or no include dirs."""
    h = hashlib.sha256()
    any_ = False
    for inc in include_dirs:
        inc = Path(inc)
        try:
            pxds = sorted(inc.rglob("*.pxd"))
        except OSError:
            continue
        for f in pxds:
            try:
                rel = f.relative_to(inc).as_posix()
                data = f.read_bytes()
            except OSError:
                continue
            any_ = True
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            h.update(data)
            h.update(b"\0")
    return h.digest() if any_ else b""


_compiler_versions: "dict[str, str]" = {}


def _compiler_fingerprint(compiler: Compiler) -> str:
    """A string identifying a specific compiler binary (path, size/mtime and
    version), so cached objects are invalidated when the toolchain changes."""
    cc = Path(compiler.cc)
    try:
        stat = cc.stat()
        stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
    except OSError:
        stamp = "?"
    key = f"{compiler.kind}|{os.path.normcase(str(cc.resolve()))}|{stamp}"
    if key not in _compiler_versions:
        version = ""
        if compiler.kind == "gcc":
            try:
                res = run_tool(
                    [str(cc), "-dumpversion"], timeout=30,
                )
                if res.returncode == 0:
                    version = res.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                version = ""
        _compiler_versions[key] = version
    return key + "|" + _compiler_versions[key]


_include_digests: "dict[str, bytes]" = {}


def _c_headers_digest(include_dir: "Path | str") -> bytes:
    """Digest of every ``.h`` file below *include_dir* (sorted by relative
    path).

    Used as the cache key input for compiled objects instead of the include
    *path*, because the same CPython headers may live at different locations:
    the CLI uses ``<sys.base_prefix>\\include`` while a packed GUI exe stages
    an identical copy into ``<exe>\\include``.  Keying on *content* makes the
    compile cache shared between the two, so a GUI build warms straight off
    the CLI cache (and vice versa).  Cached per directory for a process."""
    inc = Path(include_dir)
    key = str(inc)
    cached = _include_digests.get(key)
    if cached is not None:
        return cached
    h = hashlib.sha256()
    any_ = False
    try:
        headers = sorted(inc.rglob("*.h"))
    except OSError:
        headers = []
    for f in headers:
        try:
            rel = f.relative_to(inc).as_posix()
            data = f.read_bytes()
        except OSError:
            continue
        any_ = True
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(data)
        h.update(b"\0")
    digest = h.digest() if any_ else b""
    _include_digests[key] = digest
    return digest


def _mingw_import_lib(cc: Path, py: PythonEnv) -> Path:
    """A MinGW-compatible import library for the Python DLL (cached)."""
    classic = py.libs_dir / f"lib{py.pyname}.a"
    if classic.is_file():
        return classic
    cached = _CACHE_DIR / "implib" / f"lib{py.pyname}.a"
    if cached.is_file():
        return cached
    if py.dll is None:
        raise CompilerError(
            f"could not locate {py.pyname}.dll next to {py.base}"
        )

    gendef = cc.parent / "gendef.exe"
    dlltool = cc.parent / "x86_64-w64-mingw32-dlltool.exe"
    if not dlltool.is_file():
        dlltool = cc.parent / "dlltool.exe"
    if not (gendef.is_file() and dlltool.is_file()):
        # Some distributions (MSYS2, winlibs) come without gendef.  GNU ld can
        # link against the DLL itself: ``-L<its folder> -lpython312``.
        return py.dll

    with _work_dir("pytopyx-implib-") as work:
        try:
            run_tool(
                [str(gendef), str(py.dll)], cwd=str(work), check=True,
            )
            def_file = work / f"{py.pyname}.def"
            if not def_file.is_file():
                # gendef names the .def after the DLL's own base name.
                def_file = next(work.glob("*.def"))
            cached.parent.mkdir(parents=True, exist_ok=True)
            # Written under a private name and renamed: a second build running
            # at the same time must never link against a half-written library.
            partial = cached.with_name(f"{cached.name}.{os.getpid()}.tmp")
            # A bare file name: dlltool turns the path it is given into symbol
            # names, and the user's folder would end up in every exe.
            run_tool(
                [
                    str(dlltool),
                    "-d", str(def_file),
                    "-l", cached.name,
                    "-D", py.dll.name,
                ],
                cwd=str(work), check=True,
            )
            shutil.copyfile(work / cached.name, partial)
        except subprocess.CalledProcessError as exc:
            raise CompilerError(
                f"failed to build an import library for {py.dll.name}:\n{exc.stderr}"
            ) from exc
    try:
        os.replace(partial, cached)
    except PermissionError:
        # Another build finished first and is linking against its copy.
        partial.unlink(missing_ok=True)
        if not cached.is_file():
            raise
    return cached

def _run_cython(pyx: Path, args: "list[str]", check: bool = False):
    """Run Cython on *pyx* from the file's own folder.

    Cython writes the path it was given into the program (it shows up in
    tracebacks), so it only gets the bare file name.  PYTHONSAFEPATH keeps
    modules lying in that folder from shadowing the standard library; Python
    before 3.11 does not have it and runs from the current folder as is.
    """
    pyx = Path(pyx)
    options: dict = {}
    if sys.version_info >= (3, 11):
        options = {"cwd": str(pyx.resolve().parent),
                   "env": {**os.environ, "PYTHONSAFEPATH": "1"}}
        pyx = Path(pyx.name)
    return run_tool([sys.executable, "-m", "cython", *args, str(pyx)],
                    check=check, **options)


#: Errors of Cython whose text says nothing about the cause.
_EXPLAINED = (
    (r"local variable '(.+?)' referenced before assignment",
     "'{0}' is read where it never has a value: before its assignment, after 'del {0}' "
     "or after 'except ... as {0}'"),
    (r"can not delete variable '(.+?)' referenced in nested scope",
     "Cython cannot delete '{0}' because a nested function uses it; "
     "write '{0} = None' instead of 'del {0}'"),
)


def _cython_output(result) -> str:
    """What Cython printed, after an explanation of the errors known for it."""
    out = f"{result.stdout}\n{result.stderr}"
    hints = [
        text.format(name)
        for pattern, text in _EXPLAINED
        for name in dict.fromkeys(re.findall(pattern, out))
    ]
    return "\n".join([*hints, out])


def _cythonize(
    pyx: Path,
    c_file: Path,
    include_dirs: "Iterable[Path]" = (),
    module_name: "Optional[str]" = None,
) -> None:
    """Run Cython on *pyx* producing *c_file*.

    *module_name* (when given) is the module's ``__name__``/definition name,
    which sets package semantics (dotted names, relative imports) regardless
    of the source file stem.  The ``PyInit`` symbol is derived by Cython from
    the *last* name component; embed callers mangle it afterwards to keep it
    globally unique."""
    args = ["-3", "-o", str(Path(c_file).resolve())]
    if module_name is not None:
        args += ["--module-name", module_name]
    for inc in include_dirs:
        args += ["-I", str(Path(inc).resolve())]
    try:
        _run_cython(pyx, args, check=True)
    except subprocess.CalledProcessError as exc:
        raise CompilerError(
            f"cythonize failed for {pyx.name}:\n{_cython_output(exc)}"
        ) from exc


def _check_reserved(translator, src) -> None:
    """Fail with the code to change instead of a Cython syntax error."""
    names = translator.generator.reserved
    if names:
        raise CompilerError(
            f"{src}: {', '.join(names)} cannot be compiled: reserved word(s) in "
            "Cython; rename the variable, parameter or attribute"
        )
    if translator.generator.unsupported:
        raise CompilerError(f"{src}: " + "; ".join(translator.generator.unsupported))


def _write_pxd_deps(work: Path, pxds: dict) -> None:
    """Write ``.pxd`` interface files so ``cimport`` of local modules resolves
    during compilation from *work*.  Dotted module names (``pkg.mod``) are
    written to nested directories (``pkg/mod.pxd``), matching Cython's lookup
    rules against the include path."""
    for name, content in pxds.items():
        parts = name.split(".")
        rel = work.joinpath(*parts).with_suffix(".pxd")
        rel.parent.mkdir(parents=True, exist_ok=True)
        # Mark every leading package directory so Cython descends into it when
        # resolving ``from pkg.something cimport ...``.
        for i in range(1, len(parts)):
            (work.joinpath(*parts[:i]) / "__init__.pxd").touch(exist_ok=True)
        rel.write_text(content, encoding="utf-8")
def _vcvarsall_for(cl: Path) -> Path:
    """Locate vcvarsall.bat from a cl.exe path inside a VS install."""
    vc_dir = cl.parents[6]  # .../VC of the installation... see comments below
    candidate = vc_dir / "Auxiliary" / "Build" / "vcvarsall.bat"
    if candidate.is_file():
        return candidate
    raise CompilerError(f"could not find vcvarsall.bat near {cl}")


_msvc_envs: "dict[Path, dict[str, str]]" = {}
_msvc_lock = threading.Lock()


def _msvc_env(cl: Path) -> "dict[str, str]":
    """The environment vcvarsall.bat sets up for *cl*.

    Read once per process: the script takes more than a second."""
    with _msvc_lock:
        if cl not in _msvc_envs:
            # /u makes ``set`` print UTF-16, whatever the console code page is.
            result = run_tool(
                f'cmd /u /d /s /c "call "{_vcvarsall_for(cl)}" x64 >nul && set"',
                encoding="utf-16-le",
            )
            env = {}
            for line in result.stdout.splitlines():
                name, sep, value = line.partition("=")
                if name and sep:
                    env[name.upper()] = value
            if result.returncode != 0 or "INCLUDE" not in env:
                raise CompilerError(f"vcvarsall.bat failed for {cl}")
            _msvc_envs[cl] = env
        return _msvc_envs[cl]


def _run_cl(cl: Path, args: "list[str]"):
    return run_tool([str(cl), "/nologo", *args], env=_msvc_env(cl))
