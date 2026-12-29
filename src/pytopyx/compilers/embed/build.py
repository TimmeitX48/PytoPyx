from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from ... import nativeio
from ...translator import Translator
from .assets_module import _ASSET_VROOT, _assets_stub, _write_assets_module
from .bootstrap import (
    _write_bootstrap_pyx,
    _write_imports_manifest,
    _write_installer_script,
)
from .cache import (
    graph_cached,
    graph_store,
    graph_to_info,
    translate_cached,
    translate_store,
)
from .cc import (
    _compile_c_to_obj_cached,
    _cython_embed_cached,
    _cythonize_cached,
    _unique_flat_names,
    _link_embed_cached,
)
from ..discovery import (
    NO_COMPILER_MESSAGE,
    Compiler,
    CompilerError,
    PythonEnv,
    find_compiler,
    module_stem,
)
from .libs import _copy_package_data, _copy_package_info, _write_lib_module_plan
from .pack import (
    _auto_generate_key,
    _copy_data_dir,
    _data_modules,
    _derive_vpk_key,
    _only_code,
    _pack_data_dir,
    _resolve_native_tool,
    _set_hidden_attributes,
    _sha256_file,
)
from .runtime import external_dlls, ship_python_runtime, ship_tcl, ship_vc_runtime, without_stdlib
from .inno import _INNO_FILES, _resolve_iscc, _run_installer
from ..toolkit import (
    _ccache_key,
    _ccache_root,
    _check_reserved,
    _work_dir,
    _write_pxd_deps,
)
from ...depgraph import DependencyGraph, module_name
from ...imports import parse_file
from ...packages import installed_signature
from ... import libsdl


def _cython_version() -> "tuple[int, int, int] | None":
    """Cython version, read through the facade module so the embed
    version-rejection test can monkeypatch
    ``pytopyx.compilers.embed_build.get_cython_version``."""
    from .. import embed_build

    return embed_build.get_cython_version()


def _parallel(pairs, work_fn, jobs: "Optional[int]") -> "list":
    """Run *work_fn* over *pairs*, up to *jobs* workers at a time (min 1).

    Each unit of work is an independent subprocess (cythonize or ``gcc -c``),
    so a plain thread pool gives near-linear speedup without touching the
    shared filesystem layout (each pair writes its own output file)."""
    workers = max(1, jobs if jobs is not None else (os.cpu_count() or 1))
    if workers == 1 or len(pairs) <= 1:
        return [work_fn(p) for p in pairs]
    with ThreadPoolExecutor(max_workers=min(workers, len(pairs))) as pool:
        return list(pool.map(work_fn, pairs))


def _resolve_main_module(
    main_module: str,
    sources: "Sequence[str | Path]",
    embed_files: "dict[str, Path]",
) -> str:
    """Return the embed module name for *main_module*.

    ``--main`` accepts both a dotted module name (``src.main``) and a
    filesystem path to a project source (``run.py`` or ``demo\\run.py``),
    which is how the GUI renders its final build command.  Exact module
    names pass through untouched; paths are matched against the embedded
    sources (absolute comparison, then dotted-path and basename fallbacks)
    so a GUI-generated command line works verbatim.
    """
    if main_module in embed_files:
        return main_module
    wanted = Path(main_module)
    if wanted.suffix.lower() != ".py":
        nested = [name for name in embed_files if name.endswith("." + main_module)]
        return nested[0] if len(nested) == 1 else main_module
    abs_wanted = wanted.absolute()
    for name, src in embed_files.items():
        if src.absolute() == abs_wanted:
            return name
    dotted = ".".join(
        part
        for part in wanted.with_suffix("").parts
        if part not in (".", "")
    )
    if dotted in embed_files:
        return dotted
    if wanted.stem in embed_files:
        return wanted.stem
    return main_module


def _remove_copied_code(out_dir: Path, code: "Sequence[Path]") -> None:
    """Earlier builds copied these files next to the exe as plain text."""
    for path in code:
        old = out_dir / path.name
        try:
            if not old.samefile(path) and old.read_bytes() == path.read_bytes():
                old.unlink()
        except OSError:
            pass


def _replace_programs(out_dir: Path, programs: "Sequence[Path]") -> None:
    """Remember the *programs* built into *out_dir* and delete those of the
    previous build, which may have had other names.

    The list is kept in the cache folder.  A file that is not on it, or was
    changed since, is not ours to delete."""
    folder = os.path.normcase(out_dir.resolve())
    record = _ccache_root() / "programs" / _ccache_key(folder)
    current = {os.path.normcase(p.name) for p in programs}
    try:
        previous = dict(json.loads(record.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        previous = {}
    for name, digest in previous.items():
        old = out_dir / Path(name).name
        try:
            if os.path.normcase(old.name) not in current and _sha256_file(old) == digest:
                old.unlink()
        except OSError:
            pass  # already gone or running
    built = {p.name: _sha256_file(p) for p in programs if p.parent == out_dir}
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(built), encoding="utf-8")
    except OSError:
        pass


def _fill_packages(embed_files: "dict[str, Path]", work: Path) -> None:
    """Python imports ``plugins.x`` from a folder without ``__init__.py``;
    the embedded copy needs a real, empty package for that."""
    missing = {
        ".".join(parts[:i])
        for parts in (name.split(".") for name in embed_files)
        for i in range(1, len(parts))
    } - set(embed_files)
    if missing:
        empty = work / "empty" / "__init__.py"
        empty.parent.mkdir(exist_ok=True)
        empty.write_text("", encoding="utf-8")
        embed_files.update((name, empty) for name in sorted(missing))


def _skip_libs_hint(errors) -> str:
    """Suggest ``--skip-libs`` for unresolved stdlib C-extensions that are
    simply absent from the embedded interpreter the tool runs from."""
    names = sorted({e.name.split(".")[0] for e in errors})
    if not names:
        return ""
    other = next((e for e in errors if "is for another Python" in e.reason), None)
    if other is not None:
        return (
            f"; {other.reason}. Install the packages for that version or let "
            "PytoPyx fetch them with --autodownload"
        )
    return (
        "; if a missing C-extension is not needed by your app, pass "
        f"--skip-libs {' --skip-libs '.join(names)}"
    )


def _prune_empty(folder: Path) -> None:
    """Remove empty generated directories bottom-up without following links."""
    try:
        attributes = getattr(folder.lstat(), "st_file_attributes", 0)
        if folder.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return
        for child in folder.iterdir():
            if child.is_dir():
                _prune_empty(child)
        folder.rmdir()
    except OSError:
        # Nonempty, locked or concurrently removed.
        pass


def build_embed(
    sources: "List[str | Path]",
    out_dir: "str | Path" = "dist",
    compiler: "Optional[Compiler]" = None,
    main_module: "Optional[str]" = None,
    mode: str = "dir",
    auto: bool = True,
    data: "Sequence[str | Path]" = (),
    exe_name: "Optional[str]" = None,
    windowed: bool = False,
    skip_libs: "Sequence[str]" = (),
    pack_assets: bool = False,
    assets_mode: str = "serve",
    vpk_key: "Optional[str]" = None,
    vpk: "Optional[str | Path]" = None,
    vpk_level: int = 9,
    assets_dll: "Optional[str | Path]" = None,
    vpk_dll: "Optional[str | Path]" = None,
    strip_assets: bool = False,
    vpk_no_hidden: bool = False,
    log: "Optional[str | Path]" = None,
    dump_imports: "Optional[str | Path]" = None,
    jobs: "Optional[int]" = None,
    cache: bool = True,
    progress: "Optional[Callable[[dict], None]]" = None,
    lib_sources: "Sequence[str | Path]" = (),
    autodownload: bool = False,
    project_roots: "Sequence[str | Path]" = (),
    setup_iss: "Optional[str | Path]" = None,
    standalone: bool = True,
    full_python: bool = False,
    add_libs: "Sequence[str]" = (),
    obfuscate: bool = False,
) -> Path:
    """Translate *sources* and build a standalone application.

    Parameters
    ----------
    sources : list of str | Path
        Input ``.py`` files.  The first source (or *main_module*) becomes the
        entry point (``__main__``).
    out_dir : str | Path
        Output directory (created if needed).
    compiler : Compiler, optional
        C compiler to use; auto-detected when omitted.
    main_module : str, optional
        Module name of the entry point (defaults to the stem of *sources[0]*).
    mode : str
        ``"dir"``  (default) — a folder with the exe (own modules embedded),
        ``_libs/`` (copied pure-Python libs + C extensions) and python DLL.
        ``"setup"`` — additionally emits an installer script that packages
        the ``dir`` result into a single ``setup.exe``.
    auto : bool
        When True (default), recursively collect the project's own modules
        (imported transitively) and copy required pure-Python/C-extension
        libraries next to the exe.  When False, only the explicitly passed
        *sources* are embedded and no libraries are auto-shipped.
    data : list of str | Path
        Extra non-Python assets (frontends, configs, SQLite schemas, ...) to
        copy next to the executable, preserving each path's top-level name
        (a directory ``frontend`` lands at ``<out_dir>/frontend``).  Own
        Python modules are embedded, but arbitrary files are not — pass them
        here and resolve them at runtime relative to ``sys.executable``.
        ``.py`` files among them are embedded as well, not copied.
    exe_name : str, optional
        Name of the produced executable **without** extension (defaults to
        *main_module*, e.g. ``app`` -> ``app.exe``).
    windowed : bool
        When True, link a Windows **GUI** executable: no console window is
        created and the PE ``Subsystem`` is 2 (WINDOWS).  Default False gives
        a console app (subsystem 3).
    skip_libs : list of str
        Module-name prefixes to never ship or expand during auto-collection
        (e.g. ``["tornado", "gevent"]``).  Seed modules are never pruned; a
        hard top-level ``import`` of a listed module is an auto-collection
        error (matches the Nuitka "nofollow" behaviour).
    add_libs : list of str
        Modules or packages to add although no import leads to them: plugins,
        modules imported by a computed name, optional parts of a library.
    pack_assets : bool
        When True, every *data* directory is packed via the in-process native
        packer (``vpk.dll``) into ``_resources\\<stem>\\<stem>.pak`` (GPAK v4:
        ChaCha20-Poly1305 + zstd, entries stored with their ``<stem>/`` prefix
        so the asset server can resolve them).  The unpacked ``--data`` copies
        are never written; the reads go through the encrypted archives only.
    assets_mode : str
        ``"serve"`` (default): the generated ``_pytopyx_assets`` module starts
        the loopback HTTP server (``assetsrv.dll``) over the paks and returns
        ``http://127.0.0.1:<port>``; ``"extract"``: a fallback that reads the
        paks via ``unvpk.dll`` into a per-run temp dir and returns a
        ``file://`` URI; ``"none"``: packing is disabled.
    vpk_key : str, optional
        GPAK v4 encryption key.  All paks are v4 (authenticated, index encrypted);
        without a key the pack step raises :class:`CompilerError`.  The key is
        baked into the compiled exe as a constant.
    vpk : str | Path, optional
        Path to the ``vpk.dll`` packer (also ``PYTOPYX_VPK`` env; defaults to
        ``tooling\\vpk.dll`` then ``target\\release\\vpk.dll``).
    vpk_level : int
        zstd compression level used when paking (default 9).
    assets_dll : str | Path, optional
        Path to ``assetsrv.dll`` (also ``PYTOPYX_SERVE_DLL`` env).
    vpk_dll : str | Path, optional
        Path to ``unvpk.dll`` (also ``PYTOPYX_VPK_DLL`` env).
    strip_assets : bool
        Legacy no-op.  Packed builds never write unpacked ``--data`` copies:
        every directory ships as ``_resources\\<stem>\\<stem>.pak`` and no
        plain asset files are emitted next to the archives.
    vpk_no_hidden : bool
        When False (default) the shipped ``_resources\\vpk\\`` directory is
        given FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM.  Set True to keep
        it normally browsable.
    log : str | Path, optional
        Write the build log to this path.  Defaults to no log file; the
        diagnostics are only printed to the console.
    jobs : int, optional
        Number of parallel Cython/gcc workers when compiling modules
        (default: the machine's CPU count; ``1`` disables parallelism).
    cache : bool
        When True (default), reuse Cython/compiler artifacts from the
        persistent cache under ``%LOCALAPPDATA%\\pytopyx\\cc`` keyed by
        SHA-256 of their inputs, so unchanged modules are not re-compiled.
        Pass False to rebuild everything from scratch.
    lib_sources : list of str | Path
        Extra directories to search (besides stdlib/site-packages) when
        auto-collecting libraries, e.g. a vendored ``src`` tree of a package
        installed in editable/development mode.  Modules found there are
        treated like pure-Python libraries and shipped as bytecode to
        ``_libs/``.
    autodownload : bool
        When True and the auto-collection finds unresolvable imports, try to
        fetch the missing distributions (via :mod:`pytopyx.libsdl`, the PyPI
        JSON API) into the shared libs directory and re-collect once.  The
        libs directory itself is always auto-included at the front of the
        search dirs whenever it holds installed packages.

    standalone : bool
        Ship the Python runtime itself (standard library, VC runtime and a
        ``python312._pth``), so the app runs on machines without Python and
        ignores an installed one.  Needs *auto*.
    full_python : bool
        Ship the complete standard library.  By default the C extensions and
        development tools the program does not use are left out.

    Returns
    -------
    Path
        Path to the produced executable (or, in ``"setup"`` mode, the
        directory that holds it).
    """
    with _work_dir("pytopyx_embed_") as work:
        return _build_embed(
            sources, out_dir, compiler, main_module, mode, auto, data, exe_name,
            windowed, skip_libs, pack_assets, assets_mode, vpk_key, vpk,
            vpk_level, assets_dll, vpk_dll, strip_assets, vpk_no_hidden, log,
            dump_imports, work, jobs, cache, progress, lib_sources,
            autodownload, project_roots, setup_iss, standalone, full_python,
            add_libs, obfuscate,
        )


def _stdlib_dir(sys_dirs: "Sequence[Path]") -> "Optional[Path]":
    """The directory that holds the sources of the standard library."""
    return next((Path(d) for d in sys_dirs if (Path(d) / "os.py").is_file()), None)


def _insert_after_header(pyx: str, line: str) -> str:
    """Insert *line* below the directive comments and ``__future__`` imports,
    both of which Cython only honours at the very top of a module."""
    lines = pyx.split("\n")
    at = 0
    while at < len(lines) and lines[at].startswith("#"):
        at += 1
    for i, text in enumerate(lines):
        if text.startswith("from __future__ import"):
            at = i + 1
    lines.insert(at, line)
    return "\n".join(lines)


def _build_embed(
    sources: "List[str | Path]",
    out_dir: "str | Path",
    compiler: "Optional[Compiler]",
    main_module: "Optional[str]",
    mode: str,
    auto: bool,
    data: "Sequence[str | Path]",
    exe_name: "Optional[str]",
    windowed: bool,
    skip_libs: "Sequence[str]",
    pack_assets: bool,
    assets_mode: str,
    vpk_key: "Optional[str]",
    vpk: "Optional[str | Path]",
    vpk_level: int,
    assets_dll: "Optional[str | Path]",
    vpk_dll: "Optional[str | Path]",
    strip_assets: bool,
    vpk_no_hidden: bool,
    log: "Optional[str | Path]",
    dump_imports: "Optional[str | Path]",
    work: Path,
    jobs: "Optional[int]" = None,
    cache: bool = True,
    progress: "Optional[Callable[[dict], None]]" = None,
    lib_sources: "Sequence[str | Path]" = (),
    autodownload: bool = False,
    project_roots: "Sequence[str | Path]" = (),
    setup_iss: "Optional[str | Path]" = None,
    standalone: bool = True,
    full_python: bool = False,
    add_libs: "Sequence[str]" = (),
    obfuscate: bool = False,
) -> Path:
    """Shared implementation of :func:`build_embed` given a prepared *work*
    directory that the caller owns (and cleans up)."""

    _timings: "list[tuple[str, float]]" = []
    _open_phase: "list[Optional[str], float]" = [None, 0.0]

    def _phase(phase: "str", i: "Optional[int]" = None, n: "Optional[int]" = None, **details) -> None:
        prev, start = _open_phase
        # Progress inside a phase repeats its name.
        if phase != prev:
            now = time.monotonic()
            if prev is not None:
                _timings.append((prev, now - start))
            _open_phase[:] = phase, now
        if progress is not None:
            progress({"phase": phase, "i": i, "n": n, **details})

    sources = [Path(s) for s in sources]
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = Path(log) if log is not None else None

    if mode not in ("dir", "setup"):
        raise CompilerError(
            f"unsupported mode {mode!r}; use 'dir' or 'setup'"
        )

    if assets_mode not in ("serve", "extract", "none"):
        raise CompilerError(
            f"unsupported assets-mode {assets_mode!r}; use 'serve', 'extract' or 'none'"
        )
    if assets_mode == "none":
        pack_assets = False

    for src in sources:
        if not src.is_file():
            raise CompilerError(f"source file not found: {src}")

    for d in data:
        if not Path(d).exists():
            raise CompilerError(f"data path not found: {Path(d)}")

    # Code goes into the exe, only the rest is copied.
    code_files = [path for d in data for path in _data_modules(Path(d))]
    listed_code = [*sources, *(p for p in map(Path, data) if p in code_files)]
    data = [d for d in data if not _only_code(Path(d))]
    if pack_assets and not data:
        pack_assets = False
        # Reader DLLs of an earlier build that did pack something.
        shutil.rmtree(out_dir / "_resources" / "vpk", ignore_errors=True)

    compiler = compiler or find_compiler()
    if compiler is None:
        raise CompilerError(NO_COMPILER_MESSAGE)

    if main_module is None:
        main_module = module_stem(sources[0])

    # --- Resolve method ---
    # Embedding only supports Cython's --embed-modules (>= 3.0).  The old
    # cython_freeze fallback has been removed.
    cython_ver = _cython_version()
    if cython_ver is None or cython_ver < (3, 0, 0):
        raise CompilerError(
            "embed requires Cython >= 3.0 (for --embed-modules); "
            f"detected {cython_ver or 'none'}"
        )
    use_embed_modules = True

    # --- Auto-collect modules & libraries ---
    # module name -> source file for every project module we embed.
    embed_files: "dict[str, Path]" = {}
    extra_modules: "set[str]" = set()
    lib_plan: "list[tuple[Path, Path]]" = []  # (dest rel, source .py)
    data_dirs: "list[Path]" = []  # top-level package dirs to copy data from
    ext_libs: "list[tuple[str, Path]]" = []  # (name, binary path)
    log_entries: "list[str]" = []
    sys_dirs: "list[Path]" = []
    unused_modules: "Sequence[str]" = ()
    packages: "list[tuple[Path, str]]" = []  # (dist-info, its entry points)

    _phase("graph")
    scan_sources = list(sources)
    if pack_assets and assets_mode in ("serve", "extract"):
        scan_sources.append(_assets_stub())
    if auto:
        _probe = DependencyGraph()
        sys_dirs = _probe._sys_dirs or _probe._default_sys_dirs()
        if lib_sources:
            sys_dirs = [*[Path(p) for p in lib_sources], *sys_dirs]
        code_key = "".join(f"\0{p}" for p in code_files)
        code_key += "\0include" + "\0".join(add_libs) + installed_signature(sys_dirs)
        libs_live = libsdl.manifest_digest() + code_key
        libs_dir = libsdl.installed_dir()
        if libs_dir is not None:
            sys_dirs = [libs_dir, *sys_dirs]
        project_dirs = (
            [Path(p) for p in project_roots]
            if project_roots
            else None
        )

        # Reuse a prior auto-collection when nothing it depends on changed
        # (same entry points / roots / search dirs, every referenced source
        # byte-identical, implementation sources untouched).  Disabled when a
        # fresh import manifest is requested, so the dump always reflects the
        # actual graph.
        graph_info = None
        if cache and dump_imports is None:
            graph_info = graph_cached(
                scan_sources, project_dirs, sys_dirs, skip_libs, extra=libs_live
            )

        if graph_info is None:
            # With autodownload, fetch whatever is missing (through the shared
            # libs directory) and collect again until nothing new is missing.
            graph = None
            requested: "set[str]" = set()
            while True:
                graph = DependencyGraph(project_dirs, sys_dirs).collect(
                    scan_sources,
                    skip_libs=skip_libs,
                    extra=code_files,
                    add_libs=add_libs,
                )
                missing = {
                    e.requirement or libsdl.import_to_dist(e.name) for e in graph.errors
                } - requested
                if not autodownload or not missing:
                    break
                requested |= missing
                try:
                    installed_now = libsdl.fetch(sorted(missing), verbose=False)
                except libsdl.LibsError as exc:
                    installed_now = []
                    print(f"PytoPyx libs: auto-fetch skipped: {exc}")
                if not installed_now:
                    break
                fresh = libsdl.installed_dir()
                if fresh is None:
                    break
                if fresh not in sys_dirs:
                    sys_dirs = [fresh, *sys_dirs]
                libs_live = libsdl.manifest_digest() + code_key
            if dump_imports is not None:
                _write_imports_manifest(dump_imports, graph)
            if graph.errors:
                lines = ["PytoPyx embed: unable to auto-resolve these imports:\n"]
                for e in graph.errors:
                    imp = f"  (imported by {e.importer})" if e.importer else ""
                    lines.append(f"  - {e.name}: {e.reason}{imp}")
                if log_path is not None:
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    log_path.write_text("\n".join(lines), encoding="utf-8")
                    raise CompilerError(
                        "auto-collection found unresolvable imports (see "
                        f"{log_path.name}): "
                        + ", ".join(sorted({e.name for e in graph.errors}))
                        + _skip_libs_hint(graph.errors)
                    )
                raise CompilerError(
                    "auto-collection found unresolvable imports: "
                    + ", ".join(sorted({e.name for e in graph.errors}))
                    + _skip_libs_hint(graph.errors)
                )
            graph_info = graph_to_info(graph, _stdlib_dir(sys_dirs))
            if cache:
                graph_store(
                    scan_sources, project_dirs, sys_dirs, skip_libs, graph_info,
                    extra=libs_live,
                )
        else:
            log_entries.append(
                f"reusing cached dependency graph "
                f"({len(graph_info['embed'])} module(s))"
            )

        embed_files.update(graph_info["embed"])
        extra_modules.update(graph_info["extra"])
        lib_plan.extend(graph_info["lib_plan"])
        data_dirs.extend(graph_info["data_dirs"])
        ext_libs.extend(graph_info["ext_libs"])
        packages.extend(graph_info["packages"])
        log_entries.extend(graph_info["log_lines"])
        for note in graph_info["notes"]:
            log_entries.append(note)
            print(f"PytoPyx embed: {note}")
        if standalone and not full_python and sys.platform == "win32":
            unused_ext, unused_modules = graph_info["unused"]
            stdlib = _stdlib_dir(sys_dirs)
            ext_libs = [e for e in ext_libs if e[0] not in unused_ext]
            lib_plan = [
                (rel, src) for rel, src in lib_plan
                if stdlib is None or rel.parts[0].split(".")[0] not in unused_modules
                or not src.is_relative_to(stdlib)
            ]
            if unused_ext or unused_modules:
                text = ("left out, not used by the program: "
                        + ", ".join([*unused_ext, *unused_modules]))
                log_entries.append(text)
                print(f"PytoPyx embed: {text}")

    # In manual mode, only the explicitly listed sources are embedded.
    if not embed_files:
        roots = [Path(p) for p in project_roots] or [sources[0].parent]
        embed_files = {module_stem(sources[0]): sources[0]}
        for path in sources[1:]:
            embed_files.setdefault(module_name(path, roots), path)
        for path in code_files:
            name = module_name(path, roots)
            if name not in embed_files and parse_file(path)[1] is not None:
                embed_files[name] = path
                extra_modules.add(name)

    resolved_main = _resolve_main_module(main_module, sources, embed_files)
    if resolved_main not in embed_files:
        raise CompilerError(
            f"main module {main_module!r} not found in local modules "
            f"(available: {sorted(embed_files)}); --main accepts a module "
            "name or the path to a project .py file"
        )
    main_module = resolved_main
    own_modules = sorted(set(embed_files) - {"_pytopyx_assets"})
    print(f"PytoPyx embed: modules in the exe ({len(own_modules)}): "
          + ", ".join(own_modules))
    embedded = {Path(p).resolve() for p in embed_files.values()}
    for path in code_files:
        if path.resolve() not in embedded:
            print(f"PytoPyx embed: warning: not embedded, not valid Python or "
                  f"its name is taken: {path}")

    # Report real inputs before adding temporary generated modules.
    inputs = [*embed_files.values(), *code_files, *data_dirs, compiler.cc]
    inputs.extend(path for _, path in lib_plan)
    inputs.extend(path for _, path in ext_libs)
    transformed = {}
    if obfuscate:
        from ...obfuscation import build_sources
        try:
            transformed = build_sources({name: embed_files[name] for name in own_modules})
        except (ValueError, SyntaxError, OSError) as exc:
            raise CompilerError(f"Obfuscation failed: {exc}") from exc
        print(f"PytoPyx embed: obfuscated {len(transformed)} project modules")
    _fill_packages(embed_files, work)

    # Bootstrap is needed when we must teach the interpreter where to find
    # the shipped pure-Python/extension libraries at startup, or when dotted
    # embedded modules need their parent packages turned into real packages
    # (__path__) so submodule imports resolve through the meta path.
    embedded_packages = sorted(
        {
            prefix
            for name in embed_files
            for i in range(1, len(name.split(".")))
            if (prefix := ".".join(name.split(".")[:i])) in embed_files
        }
    )
    need_bootstrap = bool(
        lib_plan or ext_libs or embedded_packages or pack_assets or windowed
        or any(b"__file__" in Path(src).read_bytes() for src in embed_files.values())
    )

    # --- Generate the assets runtime module (packed --pack-assets builds) ---
    # A small stdlib-only module is embedded next to the app so it can start
    # the HTTP asset server (or extract fallback) at runtime and hand the
    # frontend a base URL.  It is part of the graph so it is compiled natively
    # with the key baked in as a constant.
    asset_stems: "list[str]" = []
    if pack_assets:
        # Resolve the GPAK native helpers up front: the same binaries staged
        # into _resources\vpk\ below have their SHA-256 frozen into the
        # generated assets module (D.2), which must happen before the module
        # is compiled into the exe.  The pack branch re-uses these paths.
        vpk_tool = _resolve_native_tool(vpk, "PYTOPYX_VPK", "vpk.dll")
        serve_dll = _resolve_native_tool(
            assets_dll, "PYTOPYX_SERVE_DLL", "assetsrv.dll")
        vpkg_dll = _resolve_native_tool(vpk_dll, "PYTOPYX_VPK_DLL", "unvpk.dll")
        inputs.extend(p for p in (vpk_tool, serve_dll, vpkg_dll) if p)
        asset_stems = sorted({Path(d).name for d in data if Path(d).is_dir()})
        if not vpk_key:
            vpk_key = _auto_generate_key()
            log_entries.append(
                "auto-generated GPAK v4 key (baked into the exe); pass "
                "--vpk-key to reuse it across rebuilds"
            )
        if assets_mode in ("serve", "extract"):
            dll_hashes: "dict[str, str]" = {}
            if serve_dll is not None:
                dll_hashes["assetsrv.dll"] = _sha256_file(serve_dll)
            if vpkg_dll is not None:
                dll_hashes["unvpk.dll"] = _sha256_file(vpkg_dll)
            module_py = _write_assets_module(
                work, asset_stems, vpk_key, assets_mode, dll_hashes=dll_hashes)
            embed_files["_pytopyx_assets"] = module_py

    # --- Translate .py -> .pyx ---
    # Flatten the dotted module name to a globally-unique identifier first
    # (pkg.a.b vs pkg.a_b must not collide) — it drives the .pyx/.c/.o file
    # names and the PyInit symbol, which all have to agree per module.
    flat_map = _unique_flat_names(list(embed_files))
    pyx_files: dict[str, Path] = {}  # module name -> .pyx path
    all_pxds: dict = {}

    for i, (name, src) in enumerate(embed_files.items(), 1):
        if i == 1 and progress is not None:
            _phase("translate", i, len(embed_files),
                   inputs=list(map(str, inputs)), modules=own_modules)
        else:
            _phase("translate", i, len(embed_files))
        namespace = "/".join(name.split(".")[:-1])
        # Packed assets have no real path; otherwise ``__file__`` is one.
        vroot = ""
        if pack_assets:
            vroot = _ASSET_VROOT + (("/" + namespace) if namespace else "")
        is_main = name == main_module
        # Reuse a previously translated .pyx when the module source and the
        # translation implementation are unchanged.
        cached = (
            translate_cached(src, name, vroot, is_main)
            if cache and name not in transformed
            else None
        )
        if cached is not None:
            result, pxds = cached
        else:
            t = Translator(
                absolutize_relative=True,
                dirname_file_value=vroot or None,
                uncondition_main_guard=is_main,
                # An application must behave exactly as it does in Python.
                trust_annotations=False,
            )
            if name in transformed:
                t.translate(src, dest=None, source_text=transformed[name])
            else:
                t.translate(src, dest=None)
            _check_reserved(t, src)
            # Cython derives the PyInit symbol from the .pyx *file stem*, so
            # each module gets an unambiguous flat identifier (``src.main`` ->
            # ``src_main.pyx`` -> ``PyInit_src_main``).  The dotted *import*
            # name is preserved via the bootstrap's PyImport_AppendInittab and
            # the import spec, so relative imports (``from .api import ...``)
            # resolve.
            result = t.result_source
            pxds = dict(t.pxd_files)
            if cache and name not in transformed:
                translate_store(src, name, vroot, is_main, result, pxds)
        if name in embedded_packages:
            # A parent package must already look like a package (have a
            # __path__) while its own __init__ body runs: eager imports
            # like ``from .scenes import ...`` are absolutized by the
            # translator and would otherwise raise "module ... is not a
            # package".  An empty list routes submodule lookups through the
            # meta path where the embedded inittab modules resolve.
            result = _insert_after_header(result, "__path__ = []")
        flat = flat_map[name]
        pyx = work / f"{flat}.pyx"
        pyx.write_text(result, encoding="utf-8")
        pyx_files[name] = pyx
        all_pxds.update(pxds)
    _write_pxd_deps(work, all_pxds)

    # --- Cythonize every module -> .c ---
    c_files: dict[str, Path] = {}
    module_names = list(pyx_files)

    # The entry module's .c is fully regenerated below by ``cython --embed``
    # (which adds main()/inittab registration), so skip it here to avoid the
    # throwaway cythonize the old code then overwrote.
    entry_module = main_module
    if need_bootstrap:
        entry_module = "_pytopyx_bootstrap"
    cythonize_pairs = [
        (name, pyx) for name, pyx in pyx_files.items() if name != entry_module
    ]

    def _cythonize_one(pair: "tuple[str, Path]") -> "tuple[str, Path]":
        name, pyx = pair
        c_file = work / (flat_map[name] + ".c")
        _cythonize_cached(pyx, c_file, name, cython_ver, (work,), cache=cache,
                          flat_map=flat_map)
        return name, c_file

    _phase("cythonize", 0, len(cythonize_pairs))
    _cython_done = [0]

    def _cythonize_prog(pair: "tuple[str, Path]") -> "tuple[str, Path]":
        res = _cythonize_one(pair)
        _cython_done[0] += 1
        _phase("cythonize", _cython_done[0], len(cythonize_pairs))
        return res

    for name, c_file in _parallel(cythonize_pairs, _cythonize_prog, jobs):
        c_files[name] = c_file

    if need_bootstrap:
        bootstrap_name = "_pytopyx_bootstrap"
        pyx_files[bootstrap_name] = _write_bootstrap_pyx(
            work, main_module,
            # Code nobody imports must not run at startup.
            [p for p in embedded_packages if p not in extra_modules], assets_shim=pack_assets, windowed=windowed,
            files={
                name: name.replace(".", "/")
                + ("/__init__.py" if Path(src).name == "__init__.py" else ".py")
                for name, src in embed_files.items()
            },
        )
        module_names.insert(0, bootstrap_name)

    # --- Generate embed C code (--embed-modules) ---
    main_c = work / (flat_map.get(entry_module, entry_module.replace(".", "_")) + ".c")
    _cython_embed_cached(
        modules=module_names,
        embed_into=entry_module,
        pyx_file=pyx_files[entry_module],
        output_c=main_c,
        cython_version=cython_ver,
        include_dirs=(work,),
        cache=cache,
        flat_map=flat_map,
    )
    c_files[entry_module] = main_c

    # --- Compile all .c -> .o ---
    py = PythonEnv.detect()
    obj_files: List[Path] = []

    def _compile_one(name: str) -> Path:
        obj = work / (flat_map.get(name, name.replace(".", "_")) + ".o")
        _compile_c_to_obj_cached(compiler, c_files[name], obj, py, (work,), cache=cache)
        return obj

    _phase("compile", 0, len(module_names))
    _compile_done = [0]

    def _compile_prog(name: str) -> Path:
        obj = _compile_one(name)
        _compile_done[0] += 1
        _phase("compile", _compile_done[0], len(module_names))
        return obj

    obj_files = _parallel(module_names, _compile_prog, jobs)

    # --- Link ---
    _phase("link")
    exe_stem = exe_name or main_module
    exe_name_full = exe_stem + (".exe" if sys.platform == "win32" else "")
    exe_path = out_dir / exe_name_full
    # Linked elsewhere first: a failed build keeps the previous program.
    linked = work / "link" / exe_path.name
    linked.parent.mkdir()
    _link_embed_cached(
        compiler, main_c, obj_files, linked, py, windowed=windowed, cache=cache
    )
    if not linked.is_file():
        raise CompilerError(f"build finished but {exe_path} was not produced")
    try:
        shutil.copy2(linked, exe_path)
    except PermissionError as exc:
        raise CompilerError(f"cannot replace {exe_path}: close the program first") from exc
    programs = [exe_path]

    # All project modules are embedded into the exe.  The only runtime
    # dependency is the Python DLL (CPython on Windows is a DLL); copy it
    # next to the exe so the output actually runs standalone.
    # Names in out_dir an installer has to include besides the exe.
    shipped: "list[str]" = []
    if py.dll and py.dll.is_file():
        shutil.copy2(py.dll, out_dir / py.dll.name)
        # Extensions built for the stable ABI are linked to this one.
        for folder in (py.dll.parent, Path(py.base)):
            if (folder / "python3.dll").is_file():
                shutil.copy2(folder / "python3.dll", out_dir)
                shipped.append("python3.dll")
                break
    if sys.platform == "win32":
        shipped += ship_vc_runtime(out_dir, py)
    stdlib = _stdlib_dir(sys_dirs)
    if standalone and auto and stdlib is None:
        print("PytoPyx embed: no standard library sources found; the exe will "
              "need an installed Python")
    if standalone and auto and stdlib is not None and sys.platform == "win32":
        _phase("runtime")
        shipped += ship_python_runtime(
            out_dir, py, stdlib, cache=cache, unused=unused_modules)
        lib_plan, data_dirs = without_stdlib(
            out_dir / f"{py.pyname}.zip", stdlib, lib_plan, data_dirs)
        if any(name == "_tkinter" for name, _ in ext_libs) and ship_tcl(out_dir, py):
            shipped.append("tcl")
    else:
        # A path file left by an earlier build would cut off the system Python.
        (out_dir / f"{py.pyname}._pth").unlink(missing_ok=True)
    if sys.platform == "win32":
        dlls, modules = external_dlls(data_dirs)
        planned = {rel for rel, _ in lib_plan}
        lib_plan.extend(m for m in modules if m[0] not in planned)
        for rel, dll in dlls:
            (out_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dll, out_dir / rel)
            log_entries.append(f"shipped external DLL: {rel}")
        if dlls:
            shipped.append("share")

    # Ship the auto-collected pure-Python libraries as bytecode and any
    # C extensions natively (with their native DLL dependencies), reproducing
    # their package layout under _libs/.
    has_libs = bool(lib_plan or ext_libs)
    libs_dir = out_dir / "_libs"
    if auto and libs_dir.exists():
        # The whole directory is generated; drop stale bytecode from an
        # earlier build (different graph -> different module set).
        shutil.rmtree(libs_dir)
    if has_libs:
        _phase("ship")
        libs_dir.mkdir(parents=True, exist_ok=True)
        if lib_plan:
            _write_lib_module_plan(libs_dir, lib_plan, cache=cache)
            for pkg_dir in data_dirs:
                _copy_package_data(libs_dir, pkg_dir)
        if ext_libs:
            log_entries.append("native DLL resolution:")
            def _dll_log(msg: str) -> None:
                log_entries.append(msg)
            for name, binpath in ext_libs:
                nativeio.copy_with_dependencies(
                    libs_dir, name, binpath, py.base, _dll_log
                )
        _copy_package_info(libs_dir, packages)

    # Bundle extra non-Python assets (frontends, configs, ...).  Without
    # --pack-assets each path is copied as-is preserving its top-level name.
    # With it, every *directory* is archived into a GPAK v4 pak under
    # _resources\ (entries stored with the "<stem>/" prefix so assetsrv's
    # exact full-path routing resolves them) and the reader DLLs are shipped
    # hidden in _resources\vpk\.
    resources_dir = out_dir / "_resources"

    _phase("data")
    _remove_copied_code(out_dir, listed_code)
    if not pack_assets:
        for d in data:
            data_src = Path(d)
            if not data_src.exists():
                raise CompilerError(f"data path not found: {data_src}")
            data_dest = out_dir / data_src.name
            if data_src.is_dir():
                _copy_data_dir(data_src, data_dest)
            else:
                shutil.copy2(data_src, data_dest)
            log_entries.append(f"bundled data: {data_src} -> {data_dest}")
    else:
        # --- Protected-assets (packed) branch ---
        if vpk_tool is None:
            raise CompilerError(
                "vpk.dll not found; build it in the Rust workspace (cargo "
                "build --release -p vpkpack) or pass --vpk / PYTOPYX_VPK"
            )
        if assets_mode == "serve" and serve_dll is None:
            raise CompilerError(
                "assetsrv.dll not found for --assets-mode serve; build it or pass "
                "--assets-dll / PYTOPYX_SERVE_DLL"
            )
        if assets_mode == "extract" and vpkg_dll is None:
            raise CompilerError(
                "unvpk.dll not found for --assets-mode extract; build it or pass "
                "--vpk-dll / PYTOPYX_VPK_DLL"
            )

        # Stale archives/DLLs from an earlier build are regenerated, as are
        # any plain copies at the output root (a pre-assets build left those).
        if resources_dir.exists():
            for old in resources_dir.rglob("*.pak"):
                old.unlink()
            old_vpk_dir = resources_dir / "vpk"
            if old_vpk_dir.exists():
                shutil.rmtree(old_vpk_dir)
            for stale_stem in resources_dir.iterdir():
                if stale_stem.is_dir() and stale_stem.name != "vpk":
                    shutil.rmtree(stale_stem)
        for d in data:
            stale = out_dir / Path(d).name
            if stale.is_dir():
                shutil.rmtree(stale)

        seen_stems: "set[str]" = set()
        for d in data:
            data_src = Path(d)
            if not data_src.exists():
                raise CompilerError(f"data path not found: {data_src}")
            if not data_src.is_dir():
                data_dest = resources_dir / data_src.name
                data_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(data_src, data_dest)
                log_entries.append(
                    f"bundled data (unpacked, files are not paked): {data_src}")
                continue
            stem = data_src.name
            if stem in seen_stems:
                raise CompilerError(
                    f"--data {stem!r} appears twice under --pack-assets; "
                    "asset stems must be unique"
                )
            seen_stems.add(stem)
            pak_dir = resources_dir / stem
            if pak_dir.exists():
                shutil.rmtree(pak_dir)
            pak_path = pak_dir / f"{stem}.pak"
            _pack_data_dir(work, data_src, pak_path, vpk_tool, _derive_vpk_key(vpk_key), vpk_level)
            log_entries.append(
                f"packed data: {data_src} -> {pak_path} (GPAK v4, zstd level "
                f"{vpk_level})"
            )

        vpk_dir = resources_dir / "vpk"
        vpk_dir.mkdir(parents=True, exist_ok=True)
        if serve_dll is not None:
            shutil.copy2(serve_dll, vpk_dir / "assetsrv.dll")
        if vpkg_dll is not None:
            shutil.copy2(vpkg_dll, vpk_dir / "unvpk.dll")
        if not vpk_no_hidden:
            _set_hidden_attributes(vpk_dir)
            log_entries.append("hid _resources\\vpk (FILE_ATTRIBUTE_HIDDEN|SYSTEM)")

        log_entries.append(
            "packed output ships only archives (_resources\\<stem>\\<stem>.pak); "
            "unpacked --data copies are never written"
        )

    generated = [out_dir / "_libs"] if has_libs else []
    if pack_assets:
        generated.append(resources_dir)
    else:
        generated.extend(out_dir / Path(d).name for d in data if Path(d).is_dir())
    generated.extend(out_dir / name for name in shipped if (out_dir / name).is_dir())
    original_dirs = [Path(d).resolve() for d in data if Path(d).is_dir()]
    for folder in generated:
        if folder.parent != out_dir or folder.name in ("", ".", ".."):
            continue
        target = folder.resolve()
        if any(target.is_relative_to(src) or src.is_relative_to(target) for src in original_dirs):
            continue
        _prune_empty(folder)

    if mode == "setup":
        if setup_iss is not None:
            custom = Path(setup_iss)
            if not custom.is_file():
                raise CompilerError(f"custom installer script not found: {custom}")
            script_text = custom.read_text(encoding="utf-8")
            (out_dir / "setup.iss").write_text(script_text, encoding="utf-8")
            if log_entries:
                log_entries.append(f"using custom installer script: {custom.name}")
        else:
            if not pack_assets:
                shipped += [Path(d).name for d in data]
            shipped = [name for name in shipped if (out_dir / name).exists()]
            _write_installer_script(out_dir, exe_name_full, shipped)
        earlier = {p: p.stat().st_mtime_ns for p in out_dir.glob("*.exe")}
        setup = _run_installer(out_dir)
        if setup is not None and setup.stat().st_mtime_ns != earlier.get(setup):
            programs.append(setup)
    _replace_programs(out_dir, programs)

    if log_entries and log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("\n".join(log_entries) + "\n", encoding="utf-8")

    _phase("done")
    if _timings:
        # Per-phase durations let the CLI and the GUI console panel show where
        # the build time actually went (graph/translate/cythonize/compile/link
        # are all skipped on a warm build) instead of an opaque total.
        total = sum(sec for _, sec in _timings)
        summary = "PytoPyx embed: timings: " + " ".join(
            f"{name}={sec:.2f}s" for name, sec in _timings
        ) + f" total={total:.2f}s"
        print(summary)
        if log_path is not None:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(summary + "\n")
    return exe_path
