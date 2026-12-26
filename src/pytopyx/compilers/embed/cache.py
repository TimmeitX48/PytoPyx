"""Persistent cross-run caches for the embed build: the translation phase
(``.py -> .pyx``) and the auto-collection dependency graph.

Both results are pure functions of file contents, so they key exactly like the
existing ``.c``/``.o`` ccache (SHA-256 over inputs) and live next to it under
``%LOCALAPPDATA%\\pytopyx\\cc``.  Unlike the compile cache they avoid CPU work
on *every* rebuild (not only recompilation): a warm build reuses the emitted
``.pyx`` and the resolved module set instead of re-running the AST passes and
the dependency walk.

The caches are only consulted while the implementing ``.py`` sources are
available and readable.  The copy of pytopyx embedded inside the
packaged programs has no readable ``.py`` files (its modules are compiled into
the executable), so ``_impl_digest`` returns ``None`` there and the caches
would stay permanently cold.  Those builds instead fall back to the frozen
digests baked into ``pytopyx._code_hashes`` (written by
:func:`write_code_hashes` at build time).  The constant is a pure function of
the implementation sources, so a cached graph/translation can never be reused
across differently built executables.
"""

from __future__ import annotations

import hashlib
import marshal
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ...unused_stdlib import unused_stdlib
from ..toolkit import _ccache_get, _ccache_key, _ccache_put
from .libs import _lib_ship_plan

# Frozen implementation digests for packaged builds: ``exe/build.py``
# regenerates ``src/pytopyx/_code_hashes.py``
# (via :func:`write_code_hashes`) before embedding, so the compiled copy can
# key its persistent caches even though the source ``.py`` files are not
# shipped.  Absent or stale the digests fall back to ``None`` and the caches
# are simply skipped (the cold path), which is always safe.
try:  # pragma: no cover - depends on build-time generation
    from pytopyx import _code_hashes as _baked_code_hashes  # type: ignore
except Exception:
    _baked_code_hashes = None


# Implementation files whose changes alter the *translation* output.
_TRANSLATE_IMPL = (
    "translator.py",
    "inferencer.py",
    "prover.py",
    "arrays.py",
    "dense.py",
    "libm.py",
    "parallel.py",
    "boxing.py",
    "generator.py",
    "optimize.py",
    "models.py",
    "backends.py",
    "pxd.py",
    "config.py",
    "imports.py",
)

# Implementation files whose changes alter the auto-collection *result*.
_GRAPH_IMPL = (
    "depgraph.py",
    "importscan.py",
    "imports.py",
    "modulefiles.py",
    "packages.py",
    "unused_stdlib.py",
    "compilers/embed/build.py",
    "compilers/embed/cache.py",
    "compilers/embed/libs.py",
)


def _pkg_root() -> Path:
    # .../src/pytopyx/compilers/embed/cache.py -> .../src/pytopyx
    file_path = getattr(sys.modules.get(__name__), "__file__", None)
    if not file_path:
        # Cython --embed modules do not define __file__; the digest callers
        # catch the OSError below and fall back to the baked code hashes.
        raise OSError("no __file__ (embedded build)")
    return Path(file_path).resolve().parents[2]


def _impl_digest(groups: "Sequence[Sequence[str]]") -> "Optional[str]":
    """Content digest of the ``.py`` files shaping a cache result.

    ``None`` when any listed source is missing (embedded builds have no
    readable ``.py``): callers then skip the persistent cache.
    """
    root = None
    try:
        root = _pkg_root()
    except OSError:
        return None
    h = hashlib.sha256()
    for group in groups:
        for rel in group:
            try:
                h.update((root / rel).read_bytes())
            except OSError:
                return None
            h.update(b"\0")
    return h.hexdigest()[:32]


def _baked_impl_digest(attr: str) -> "Optional[str]":
    """Fall back to the digest frozen into ``pytopyx._code_hashes`` at build
    time (packaged builds have no readable implementation sources)."""
    if _baked_code_hashes is None:
        return None
    value = getattr(_baked_code_hashes, attr, None)
    if not isinstance(value, str) or len(value) != 32:
        return None
    return value


def write_code_hashes(target: "str | Path") -> Path:
    """Write the ``_code_hashes`` module for embedded builds and return it.

    The packaged GUI/CLI have no readable ``.py`` implementation files, so
    ``_impl_digest`` cannot compute a cache key there.  The digest is a pure
    function of the sources this very build compiles, so freezing it into the
    executable (as ``pytopyx._code_hashes``) lets the embedded copy reuse the
    same persistent translate/graph caches -- and because the constant changes
    whenever the implementation changes, a cache can never leak across
    executables built from different code.
    """
    target = Path(target)
    translate = _impl_digest((_TRANSLATE_IMPL,))
    graph = _impl_digest((_GRAPH_IMPL,))
    if not translate or not graph:
        raise RuntimeError(
            "cannot snapshot implementation code (sources unreadable)"
        )
    target.write_text(
        "# Generated by pytopyx.compilers.embed.cache.write_code_hashes -- "
        "do not edit.\n"
        f"_TRANSLATE_IMPL_SHA = {translate!r}\n"
        f"_GRAPH_IMPL_SHA = {graph!r}\n",
        encoding="utf-8",
    )
    return target


def translate_impl_digest() -> "Optional[str]":
    digest = _impl_digest((_TRANSLATE_IMPL,))
    if digest is not None:
        return digest
    return _baked_impl_digest("_TRANSLATE_IMPL_SHA")


def graph_impl_digest() -> "Optional[str]":
    digest = _impl_digest((_GRAPH_IMPL,))
    if digest is not None:
        return digest
    return _baked_impl_digest("_GRAPH_IMPL_SHA")


# ---------------------------------------------------------------------------
# Translation cache (.py -> .pyx + pxd map)
# ---------------------------------------------------------------------------

def _translate_key(
    src: Path, name: str, vroot: str, is_main: bool, impl: str, parallel: bool = False
) -> str:
    return _ccache_key(
        "translate",
        src.read_bytes(),
        name,
        vroot or "",
        "main" if is_main else "mod",
        impl,
        "parallel" if parallel else "",
    )


def translate_cached(
    src: Path, name: str, vroot: str, is_main: bool, parallel: bool = False
) -> "Optional[Tuple[str, Dict[str, str]]]":
    """Return the cached ``(pyx text, pxd map)`` for a module, or None."""
    impl = translate_impl_digest()
    if impl is None:
        return None
    cached = _ccache_get(
        "pyx", _translate_key(src, name, vroot, is_main, impl, parallel))
    if cached is None:
        return None
    try:
        payload = marshal.loads(cached.read_bytes())
    except (OSError, ValueError, EOFError):
        return None
    pyx = payload.get("pyx")
    pxds = payload.get("pxds")
    if not isinstance(pyx, str) or not isinstance(pxds, dict):
        return None
    return pyx, {
        k: v
        for k, v in pxds.items()
        if isinstance(k, str) and isinstance(v, str)
    }


def translate_store(
    src: Path,
    name: str,
    vroot: str,
    is_main: bool,
    pyx: str,
    pxds: "Dict[str, str]",
    parallel: bool = False,
) -> None:
    """Persist a translation result so later builds can skip the AST passes."""
    impl = translate_impl_digest()
    if impl is None:
        return
    key = _translate_key(src, name, vroot, is_main, impl, parallel)
    payload = marshal.dumps({"pyx": pyx, "pxds": dict(pxds)})
    with tempfile.NamedTemporaryFile(
        prefix="ptp-pyxcache-", suffix=".bin", delete=False
    ) as tf:
        tf.write(payload)
        tmp = Path(tf.name)
    try:
        _ccache_put("pyx", key, tmp)
    finally:
        tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Auto-collection graph snapshot
# ---------------------------------------------------------------------------

def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def _file_matches(path: Path, digest: str) -> bool:
    return path.is_file() and _file_sha(path) == digest


def _dir_digest(path: Path) -> str:
    """SHA-256 over every file under *path* (relative name + bytes), so a
    changed, added or removed data file invalidates the graph snapshot."""
    h = hashlib.sha256()
    for f in sorted(path.rglob("*")):
        if not f.is_file():
            continue
        h.update(f.relative_to(path).as_posix().encode("utf-8"))
        h.update(b"\0")
        h.update(f.read_bytes())
    return h.hexdigest()


def _graph_key(
    sources: "Sequence[Path]",
    project_dirs: "Optional[Sequence[Path]]",
    sys_dirs: "Sequence[Path]",
    skip_libs: "Sequence[str]",
    impl: str,
    extra: str = "",
) -> str:
    return _ccache_key(
        "graph",
        "\x00".join(str(s) for s in sources),
        "\x00".join(str(p) for p in (project_dirs or ())),
        "\x00".join(str(p) for p in sys_dirs),
        repr(sorted(skip_libs)),
        impl,
        extra,
    )


def graph_to_info(graph, stdlib: "Optional[Path]" = None) -> dict:
    """Derive everything the build needs from a collected graph, plus the log
    lines that describe it.  Shared by the cold (full) and warm (snapshot)
    paths so the two always agree.

    Shape (what ``graph_cached`` returns as well)::

        embed        {module name: Path}         project modules to embed
        lib_plan     [(dest rel Path, src Path)] pure-Python libs to ship
        extra        [module name]               embedded, but not imported
        data_dirs    [Path]                      package-data dirs to copy
        ext_libs     [(name, binary Path)]       C extensions to copy
        created_inits[Path]                      empty __init__ files written
        unused       [[str], [str]]              library parts to leave out
        packages     [(dist-info Path, str)]     packages the program can look
                                                 up, with their entry points
        notes        [str]                       lines to show to the user
        log_lines    [str]                       build-log summary lines
    """
    embed = {
        node.name: node.path
        for node in graph.locals
        if node.path is not None and node.pure_python
    }
    lib_plan, data_dirs = _lib_ship_plan(graph)
    ext = [
        (node.name, node.path)
        for node in graph.ext_libs
        if node.path is not None
    ]
    lines: "List[str]" = []
    if graph.created_inits:
        lines.append("universal-package fixup: wrote empty __init__.py for")
        lines.extend(f"  - {p}" for p in graph.created_inits)
    if lib_plan:
        lines.append(
            "auto-shipping "
            f"{len(lib_plan)} pure-Python module(s): "
            + ", ".join(
                sorted({rel.parent.as_posix() or rel.name for rel, _ in lib_plan})
            )
        )
    if data_dirs:
        lines.append(
            "auto-shipping package data from: "
            + ", ".join(sorted(d.name for d in data_dirs))
        )
    if ext:
        lines.append(
            f"auto-shipping {len(ext)} C-extension(s): "
            + ", ".join(sorted({n for n, _ in ext}))
        )
    if graph.skips:
        lines.append(f"auto-skipping {len(graph.skips)} import(s):")
        lines.extend(
            f"  - {name}: {reason}{f' (via {imp})' if imp else ''}"
            for name, reason, imp in sorted(graph.skips)
        )
    notes: "List[str]" = []
    if graph.left_out:
        notes.append(
            "optional packages left out (add with --include): " + ", ".join(
                f"{name} (used by {', '.join(by)})" for name, by in graph.left_out.items()))
    if graph.unknown_imports:
        notes.append(
            "warning: modules imported by a computed name are not found, add them "
            "with --include: " + ", ".join(graph.unknown_imports))
    return {
        "embed": embed,
        "extra": [node.name for node in graph.locals if node.extra],
        "lib_plan": lib_plan,
        "data_dirs": data_dirs,
        "ext_libs": ext,
        "created_inits": list(graph.created_inits),
        "unused": [sorted(names) for names in unused_stdlib(graph, stdlib)],
        "packages": [
            (package.info, package.entry_points_of(graph.nodes))
            for package in graph.packages
        ],
        "notes": notes,
        "log_lines": lines,
    }


def _store_graph_snapshot(key: str, info: dict) -> None:
    """Serialize *info* with per-file digests for later validation."""
    payload = {
        "embed": [
            (name, str(path), _file_sha(path))
            for name, path in info["embed"].items()
        ],
        "extra": info.get("extra", []),
        "lib_plan": [
            (dest.as_posix(), str(src), _file_sha(src))
            for dest, src in info["lib_plan"]
        ],
        "ext_libs": [
            (name, str(path), _file_sha(path)) for name, path in info["ext_libs"]
        ],
        "data_dirs": [
            (str(path), _dir_digest(path)) for path in info["data_dirs"]
        ],
        "created_inits": [
            str(path) for path in info["created_inits"] if path.is_file()
        ],
        "unused": info.get("unused", [[], []]),
        "packages": [(str(path), text) for path, text in info.get("packages", [])],
        "notes": info.get("notes", []),
        "log_lines": info["log_lines"],
    }
    with tempfile.NamedTemporaryFile(
        prefix="ptp-graph-", suffix=".bin", delete=False
    ) as tf:
        tf.write(marshal.dumps(payload))
        tmp = Path(tf.name)
    try:
        _ccache_put("graph", key, tmp)
    finally:
        tmp.unlink(missing_ok=True)


def _graph_snapshot_valid(payload: dict) -> bool:
    try:
        for _name, p, dig in payload["embed"]:
            if not _file_matches(Path(p), dig):
                return False
        for _dest, s, dig in payload["lib_plan"]:
            if not _file_matches(Path(s), dig):
                return False
        for _name, p, dig in payload["ext_libs"]:
            if not _file_matches(Path(p), dig):
                return False
        for p, dig in payload["data_dirs"]:
            if not Path(p).is_dir() or _dir_digest(Path(p)) != dig:
                return False
        for p in payload["created_inits"]:
            if not Path(p).is_file():
                return False
        for p, _text in payload["packages"]:
            if not Path(p).is_dir():
                return False
        if not isinstance(payload.get("log_lines"), list):
            return False
    except (KeyError, TypeError, OSError):
        return False
    return True


def _graph_snapshot_to_info(payload: dict) -> dict:
    return {
        "embed": {name: Path(path) for name, path, _ in payload["embed"]},
        "extra": payload["extra"],
        "lib_plan": [(Path(dest), Path(src)) for dest, src, _ in payload["lib_plan"]],
        "data_dirs": [Path(path) for path, _ in payload["data_dirs"]],
        "ext_libs": [(name, Path(path)) for name, path, _ in payload["ext_libs"]],
        "created_inits": [Path(path) for path in payload["created_inits"]],
        "unused": payload["unused"],
        "packages": [(Path(path), text) for path, text in payload["packages"]],
        "notes": payload["notes"],
        "log_lines": payload["log_lines"],
    }


def graph_cached(
    sources: "Sequence[Path]",
    project_dirs: "Optional[Sequence[Path]]",
    sys_dirs: "Sequence[Path]",
    skip_libs: "Sequence[str]",
    extra: str = "",
) -> "Optional[dict]":
    """Return the reused auto-collection info when every referenced source is
    unchanged, else None.  Same output shape as :func:`graph_to_info`.
    *extra* folds arbitrary volatility (e.g. the installed-libs manifest
    digest) into the cache key."""
    impl = graph_impl_digest()
    if impl is None:
        return None
    key = _graph_key(sources, project_dirs, sys_dirs, skip_libs, impl, extra)
    cached = _ccache_get("graph", key)
    if cached is None:
        return None
    try:
        payload = marshal.loads(cached.read_bytes())
    except (OSError, ValueError, EOFError):
        return None
    if not _graph_snapshot_valid(payload):
        return None
    return _graph_snapshot_to_info(payload)


def graph_store(
    sources: "Sequence[Path]",
    project_dirs: "Optional[Sequence[Path]]",
    sys_dirs: "Sequence[Path]",
    skip_libs: "Sequence[str]",
    info: dict,
    extra: str = "",
) -> None:
    """Persist a full auto-collection result for later builds."""
    impl = graph_impl_digest()
    if impl is None:
        return
    key = _graph_key(sources, project_dirs, sys_dirs, skip_libs, impl, extra)
    _store_graph_snapshot(key, info)