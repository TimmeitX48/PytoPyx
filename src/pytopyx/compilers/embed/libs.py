from __future__ import annotations

import os
import py_compile
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..toolkit import _ccache_get, _ccache_key, _ccache_put

# Directory listings, memoized because ``_on_disk_relative`` asks for the
# exact on-disk spelling of every path component and the same site-packages
# dirs are re-walked for hundreds of modules in one build (pathlib iterdir on
# every component of every file made ``_lib_ship_plan`` a ~200s hotspot).
_import_case_cache: "dict[str, dict[str, str]]" = {}


def _dir_case_map(path: Path) -> "dict[str, str]":
    """Lowercased name -> exact on-disk name for every entry in *path*."""
    key = os.path.normcase(str(path))
    cached = _import_case_cache.get(key)
    if cached is not None:
        return cached
    mapping: "dict[str, str]" = {}
    try:
        for entry in path.iterdir():
            mapping.setdefault(entry.name.lower(), entry.name)
    except OSError:
        pass
    _import_case_cache[key] = mapping
    return mapping


def _on_disk_relative(node_path: Path, site_root: Path) -> Path:
    """Return *node_path*'s path under *site_root* using the exact on-disk
    spelling for every component.

    The import machinery caches directory listings per entry point in a
    case-sensitive dict even on case-insensitive filesystems, so a module file
    must be reproduced under the real file name (pywebview ships
    ``webview/Window.py``; ``webview/window.pyc`` would be unimportable)."""
    comps: "list[str]" = []
    cur = site_root
    for part in node_path.parts[len(site_root.parts):]:
        real = _dir_case_map(cur).get(part.lower(), part)
        comps.append(real)
        cur = cur / real
    return Path(*comps)


def _lib_ship_plan(graph) -> "tuple[list[tuple[Path, Path]], list[Path]]":
    """Plan the exact files to reproduce under ``_libs/`` from *graph*.

    The graph only contains modules that are actually reachable, so -- unlike
    shipping whole top-level package trees -- only those modules are emitted,
    plus the ``__init__.py`` of every ancestor package they live in (Python's
    parent-package lookup).  Packages that bundle native extensions are the
    exception: the C code imports helper modules through CPython at load time
    (invisible to the static walk), so every ``.py`` in such a package is
    planned and its ``<pkg>.libs`` sibling directory (which holds the
    extension's companion DLLs, e.g. numpy's openblas) is collected as data.

    Non-``.py`` package data (``js/``, DLLs, cached resources) that lives in
    an affected top-level package is collected too so runtimes like pywebview
    and pythonnet keep working.

    Returns ``(plan, data_dirs)`` where *plan* is a list of
    ``(dest_relative_path, source_path)`` pairs (``dest`` still carries the
    ``.py`` suffix -- bytecode is written by the caller) and *data_dirs* lists
    the distinct top-level package directories whose non-Python files must be
    preserved.
    """
    plan: "list[tuple[Path, Path]]" = []
    seen: "set[tuple[str, str]]" = set()
    data_dirs: "list[Path]" = []
    seen_data: "set[str]" = set()

    for node in graph.pure_libs:
        if node.path is None:
            continue
        parts = node.name.split(".")
        root = None
        if len(parts) > 1 or node.path.name == "__init__.py":
            root = _ancestor_named(node.path.parent, parts[0])
        # Destination layout mirrors the source install: a package node's
        # relative path starts at the site dir that holds it (e.g.
        # site-packages/webview/... -> webview/...), a flat module's relative
        # path is anchored at its own parent (site-packages/bottle.py -> bottle.py).
        site_root: Path = (root.parent if root is not None else node.path.parent)
        native_pkg = root is not None and _is_native_backed(root)
        if root is not None:
            key = os.path.normcase(str(root))
            if key not in seen_data:
                seen_data.add(key)
                data_dirs.append(root)
            if native_pkg:
                # Native-backed packages may load helpers from C code that the
                # static walk never sees (numpy._core._exceptions, ...), and
                # companion DLLs live in a ``<pkg>.libs`` *sibling* directory
                # (e.g. ``numpy.libs``).  Ship the whole package and that dir.
                _plan_whole_package(plan, seen, root, site_root)
                for libs_sib in _companion_libs_dirs(root):
                    key2 = os.path.normcase(str(libs_sib))
                    if key2 not in seen_data:
                        seen_data.add(key2)
                        data_dirs.append(libs_sib)
                continue
        # Ancestor package markers: importing ``pkg.sub.mod`` first imports
        # ``pkg`` and ``pkg.sub``, so every parent package with an on-disk
        # __init__.py must be reproduced (its bytecode is a plain module file).
        cur = node.path.parent
        while root is not None and cur != root:
            init = cur / "__init__.py"
            if init.is_file():
                rel = _on_disk_relative(init, site_root)
                _plan_add(plan, seen, rel, init)
            cur = cur.parent
        init = root / "__init__.py" if root is not None else node.path.parent / "__init__.py"
        if init.is_file():
            rel = _on_disk_relative(init, site_root)
            _plan_add(plan, seen, rel, init)
        _plan_add(plan, seen, _on_disk_relative(node.path, site_root), node.path)
    return plan, data_dirs


def _ancestor_named(start: Path, name: str) -> "Path | None":
    """Walk up from *start* to the nearest ancestor directory whose basename
    equals *name*; return ``None`` if the root is reached first."""
    cur = start
    while True:
        if cur.name == name:
            return cur
        if cur.parent == cur:
            return None
        cur = cur.parent


_NATIVE_SUFFIXES = frozenset((".pyd", ".so", ".dylib"))

# ``_is_native_backed`` scans a whole package tree; memoize per directory with
# an mtime signature so an unchanged package is scanned once.
_native_backed_cache: "dict[str, tuple[tuple, bool]]" = {}


def _package_signature(pkg_dir: Path) -> "tuple":
    """Cheap fingerprint of *pkg_dir*: its own mtime plus the mtime of each
    direct subdirectory.  A file added anywhere in the tree bumps the mtime of
    its own directory (a subdir mtime is already in the signature), so the
    native/whole-package scans are correctly invalidated without re-walking the
    whole tree to find out."""
    try:
        root_mtime = int(pkg_dir.stat().st_mtime_ns)
    except OSError:
        return ("?",)
    subs = []
    try:
        for entry in pkg_dir.iterdir():
            if entry.is_dir():
                try:
                    subs.append((entry.name, int(entry.stat().st_mtime_ns)))
                except OSError:
                    continue
    except OSError:
        pass
    return (root_mtime, tuple(sorted(subs)))


def _is_native_backed(pkg_dir: Path) -> bool:
    """True when *pkg_dir* ships its own C extensions anywhere under it."""
    if not pkg_dir.is_dir():
        return False
    key = os.path.normcase(str(pkg_dir))
    signature = _package_signature(pkg_dir)
    cached = _native_backed_cache.get(key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    result = _scan_for_native(pkg_dir)
    _native_backed_cache[key] = (signature, result)
    return result


def _scan_for_native(pkg_dir: Path) -> bool:
    try:
        for f in pkg_dir.rglob("*"):
            if "__pycache__" in f.parts:
                continue
            if f.is_file() and f.suffix.lower() in _NATIVE_SUFFIXES:
                return True
    except OSError:
        return False
    return False


def _companion_libs_dirs(pkg_dir: Path) -> "list[Path]":
    """Return the sibling ``<name>.libs``/``<name>_libs``/``<name>-libs``
    directories that hold a native-backed package's companion DLLs (numpy's
    openblas lives in ``numpy.libs`` next to the ``numpy`` package)."""
    candidates = [
        pkg_dir.parent / f"{pkg_dir.name}.libs",
        pkg_dir.parent / f"{pkg_dir.name}_libs",
        pkg_dir.parent / f"{pkg_dir.name}-libs",
    ]
    return [c for c in candidates if c.is_dir()]


def _plan_whole_package(
    plan: "list[tuple[Path, Path]]",
    seen: "set[tuple[str, str]]",
    pkg_dir: Path,
    site_root: Path,
) -> None:
    """Plan every ``.py`` file under *pkg_dir*, mirroring its layout relative
    to *site_root*.  Used for native-backed packages whose C code may import
    helper modules that the static dependency walk cannot see.  The scan is
    memoized per (directory, mtime-signature) because every module of a native
    package triggers a full re-plan."""
    for rel, src in _whole_package_items(pkg_dir, site_root):
        _plan_add(plan, seen, rel, src)


_whole_package_cache: "dict[str, tuple[tuple, tuple]]" = {}


def _whole_package_items(
    pkg_dir: Path,
    site_root: Path,
) -> "tuple[tuple[Path, Path], ...]":
    """(rel, src) pairs for every module under *pkg_dir*, computed once per
    mtime signature."""
    key = os.path.normcase(str(pkg_dir)) + "\0" + os.path.normcase(str(site_root))
    signature = _package_signature(pkg_dir)
    cached = _whole_package_cache.get(key)
    if cached is not None and cached[0] == signature:
        return cached[1]
    items: "list[tuple[Path, Path]]" = []
    for f in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in f.parts:
            continue
        items.append((_on_disk_relative(f, site_root), f))
    result: "tuple[tuple[Path, Path], ...]" = tuple(items)
    _whole_package_cache[key] = (signature, result)
    return result


def _plan_add(
    plan: "list[tuple[Path, Path]]",
    seen: "set[tuple[str, str]]",
    rel: Path,
    src: Path,
) -> None:
    """Add ``(rel, src)`` to *plan* unless this source was already planned."""
    key = (os.path.normcase(str(rel)), str(src))
    if key in seen:
        return
    seen.add(key)
    plan.append((rel, src))


def _safe_dest(libs_dir: Path, dest: Path) -> bool:
    """True when *dest* resolves inside *libs_dir* (never escapes it)."""
    libs_root = libs_dir.resolve()
    try:
        resolved = dest.resolve()
    except OSError:
        return False
    return resolved == libs_root or libs_root in resolved.parents


def _compile_one_lib(
    dest: Path, src: Path, cache: bool = True, name: "str | None" = None
) -> None:
    """Compile *src* to the bytecode file *dest*.

    *name* is the path recorded in the bytecode (shown in tracebacks); it is
    relative so the build machine's folders do not end up in shipped files."""
    name = name or src.name
    dest.parent.mkdir(parents=True, exist_ok=True)

    def _compile() -> None:
        # Parallel jobs ship many .pyc side by side; a concurrent writer (or a
        # slow antivirus scanner) can briefly hold the destination and make
        # py_compile's atomic rename fail with WinError 5, so retry.
        last: "OSError | None" = None
        for attempt in range(5):
            try:
                py_compile.compile(str(src), cfile=str(dest), dfile=name,
                                   doraise=False)
                return
            except PermissionError as exc:  # noqa: PERF203
                last = exc
                time.sleep(0.2 * (attempt + 1))
        raise last  # type: ignore[misc]

    if cache:
        # The .pyc is a pure function of the source + interpreter version, so
        # a warm rebuild copies it back instead of re-running py_compile over
        # every shipped library.
        key = _ccache_key(
            "lib-pyc",
            name,
            src.read_bytes(),
            ".".join(map(str, sys.version_info[:3])),
        )
        cached = _ccache_get("pyc", key)
        if cached is not None:
            shutil.copy2(cached, dest)
            return
        _compile()
        _ccache_put("pyc", key, dest)
    else:
        _compile()


def _write_lib_module_plan(
    libs_dir: Path,
    plan: "list[tuple[Path, Path]]",
    cache: bool = True,
) -> None:
    """Compile every module planned by :func:`_lib_ship_plan` to ``.pyc`` under
    *libs_dir*, preserving the on-disk relative layout.  Compilation is
    embarrassingly parallel; the bytecode is deterministic in the source, so
    shuffling the order across threads does not matter."""

    def _compile_one(dest: Path, src: Path) -> None:
        name = dest.relative_to(libs_dir).with_suffix(".py").as_posix()
        _compile_one_lib(dest, src, cache=cache, name=name)

    items: "list[tuple[Path, Path]]" = []
    for rel, src in plan:
        dest = libs_dir / rel.with_suffix(".pyc")
        if not _safe_dest(libs_dir, dest):
            continue
        items.append((dest, src))
    if not items:
        return
    workers = max(1, min(os.cpu_count() or 1, len(items)))
    if workers == 1:
        for dest, src in items:
            _compile_one(dest, src)
        return
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(lambda p: _compile_one(*p), items))


def _copy_package_data(libs_dir: Path, pkg_dir: Path) -> None:
    """Preserve the non-Python data of a top-level package under
    ``*libs_dir*/<pkg>/`` (templates, ``js/``, DLLs, ...).

    Python sources are handled by :func:`_write_lib_module_plan` (bytecode),
    so ``.py`` files are skipped here.  C extensions are copied as-is: a
    native-backed package's C code may load helper modules invisible to the
    static walk (e.g. ``Cython._shared`` imported by ``Cython/Utils.pyd``),
    so every ``.pyd``/``.so``/``.dylib`` in the package is reproduced even when
    the graph only resolved one of them via ``import``.  Documentation and
    test suites are skipped -- they are only useful to developers, not the
    running app (and can weigh several MB, e.g. pygame's ``docs/``)."""
    dest_root = libs_dir / pkg_dir.name
    for f in sorted(pkg_dir.rglob("*")):
        if f.is_dir():
            continue
        if _is_strippable_data_path(f, pkg_dir):
            continue
        if "__pycache__" in f.parts:
            continue
        if f.suffix.lower() in (".py",):
            continue
        dest = dest_root / f.relative_to(pkg_dir)
        if not _safe_dest(libs_dir, dest):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dest)


# Loose top-level directories that exist only for development (docs, test
# suites, examples).  Skip them wholesale when copying package data.
_STRIPPABLE_DATA_DIRS = frozenset(
    {"docs", "doc", "test", "tests", "testing", "examples", "example"}
)


def _is_strippable_data_path(path: Path, pkg_dir: Path) -> bool:
    """True when *path* sits inside a dev-only directory (``docs/``,
    ``tests/``, ``examples/``) directly under the package root."""
    rel = path.relative_to(pkg_dir)
    first = rel.parts[0].lower() if rel.parts else ""
    return first in _STRIPPABLE_DATA_DIRS


def _copy_package_info(libs_dir: Path, packages: "list[tuple[Path, str]]") -> None:
    """Ship what ``importlib.metadata`` reads, and the licenses.  ``RECORD`` and
    ``direct_url.json`` describe the build machine and stay behind."""
    for info, entry_points in packages:
        dest = libs_dir / info.name
        dest.mkdir(parents=True, exist_ok=True)
        for f in info.iterdir():
            name = f.name.lower()
            if name in ("metadata", "top_level.txt") or name.startswith(
                    ("license", "licence", "copying", "notice")):
                if f.is_dir():
                    shutil.copytree(f, dest / f.name, dirs_exist_ok=True)
                else:
                    shutil.copy2(f, dest / f.name)
        if entry_points:
            (dest / "entry_points.txt").write_text(entry_points, encoding="utf-8")
