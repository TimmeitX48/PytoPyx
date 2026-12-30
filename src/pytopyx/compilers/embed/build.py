from __future__ import annotations

import itertools
import json
import os
import shutil
import stat
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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


@dataclass(frozen=True)
class _Options:
    """The parameters of :func:`build_embed`, which documents them."""

    sources: List[Path]
    out_dir: Path
    compiler: Optional[Compiler]
    main_module: Optional[str]
    mode: str
    auto: bool
    data: Sequence[str | Path]
    exe_name: Optional[str]
    windowed: bool
    skip_libs: Sequence[str]
    pack_assets: bool
    assets_mode: str
    vpk_key: Optional[str]
    vpk: Optional[str | Path]
    vpk_level: int
    assets_dll: Optional[str | Path]
    vpk_dll: Optional[str | Path]
    strip_assets: bool
    vpk_no_hidden: bool
    log: Optional[str | Path]
    dump_imports: Optional[str | Path]
    jobs: Optional[int]
    cache: bool
    progress: Optional[Callable[[dict], None]]
    lib_sources: Sequence[str | Path]
    autodownload: bool
    project_roots: Sequence[str | Path]
    setup_iss: Optional[str | Path]
    standalone: bool
    full_python: bool
    add_libs: Sequence[str]
    obfuscate: bool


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
    options = _Options(
        sources=[Path(p) for p in sources],
        out_dir=Path(out_dir),
        compiler=compiler,
        main_module=main_module,
        mode=mode,
        auto=auto,
        data=data,
        exe_name=exe_name,
        windowed=windowed,
        skip_libs=skip_libs,
        pack_assets=pack_assets,
        assets_mode=assets_mode,
        vpk_key=vpk_key,
        vpk=vpk,
        vpk_level=vpk_level,
        assets_dll=assets_dll,
        vpk_dll=vpk_dll,
        strip_assets=strip_assets,
        vpk_no_hidden=vpk_no_hidden,
        log=log,
        dump_imports=dump_imports,
        jobs=jobs,
        cache=cache,
        progress=progress,
        lib_sources=lib_sources,
        autodownload=autodownload,
        project_roots=project_roots,
        setup_iss=setup_iss,
        standalone=standalone,
        full_python=full_python,
        add_libs=add_libs,
        obfuscate=obfuscate,
    )
    with _work_dir("pytopyx_embed_") as work:
        return _build_embed(options, work)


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


_BOOTSTRAP = "_pytopyx_bootstrap"


def _check_platform() -> None:
    if sys.platform != "win32":
        raise CompilerError(
            "embed makes Windows programs and works on Windows only; "
            "'build' compiles a module for this system"
        )


def _check_options(options: _Options) -> None:
    if options.mode not in ("dir", "setup"):
        raise CompilerError(
            f"unsupported mode {options.mode!r}; use 'dir' or 'setup'"
        )
    if options.assets_mode not in ("serve", "extract", "none"):
        raise CompilerError(
            f"unsupported assets-mode {options.assets_mode!r}; "
            "use 'serve', 'extract' or 'none'"
        )
    for src in options.sources:
        if not src.is_file():
            raise CompilerError(f"source file not found: {src}")
    for d in options.data:
        if not Path(d).exists():
            raise CompilerError(f"data path not found: {Path(d)}")


def _supported_cython() -> "tuple[int, ...]":
    """Embedding needs ``--embed-modules``, which Cython has since 3.0."""
    version = _cython_version()
    if version is None or version < (3, 0, 0):
        raise CompilerError(
            "embed requires Cython >= 3.0 (for --embed-modules); "
            f"detected {version or 'none'}"
        )
    return version


class _Phases:
    """Reports the progress of a build and measures its phases."""

    def __init__(self, report: "Optional[Callable[[dict], None]]"):
        self.report = report
        self.timings: "list[tuple[str, float]]" = []
        self.current: "Optional[str]" = None
        self.started = 0.0

    def __call__(self, phase: str, i: "Optional[int]" = None,
                 n: "Optional[int]" = None, **details) -> None:
        # Progress inside a phase repeats its name.
        if phase != self.current:
            now = time.monotonic()
            if self.current is not None:
                self.timings.append((self.current, now - self.started))
            self.current, self.started = phase, now
        if self.report is not None:
            self.report({"phase": phase, "i": i, "n": n, **details})

    def summary(self) -> str:
        total = sum(sec for _, sec in self.timings)
        return "PytoPyx embed: timings: " + " ".join(
            f"{name}={sec:.2f}s" for name, sec in self.timings
        ) + f" total={total:.2f}s"


def _build_embed(options: _Options, work: Path) -> Path:
    """Shared implementation of :func:`build_embed` given a prepared *work*
    directory that the caller owns (and cleans up)."""
    options.out_dir.mkdir(parents=True, exist_ok=True)
    _check_options(options)
    _check_platform()
    build = _Build(options, work)
    build.collect()
    build.select_main()
    build.prepare()
    build.translate()
    build.cythonize()
    build.link(build.compile())
    build.ship_runtime()
    build.ship_libraries()
    build.ship_data()
    build.prune()
    if options.mode == "setup":
        build.make_installer()
    _replace_programs(build.out_dir, build.programs)
    build.finish()
    return build.programs[0]


class _Build:
    """One run of :func:`build_embed`: its stages, in the order of
    :func:`_build_embed`, and what they hand to each other."""

    def __init__(self, options: _Options, work: Path):
        self.options = options
        self.work = work
        self.out_dir = options.out_dir
        self.log_path = Path(options.log) if options.log is not None else None
        self.log: "list[str]" = []
        self.phase = _Phases(options.progress)

        # Code goes into the exe, only the rest is copied.
        self.code_files = [p for d in options.data for p in _data_modules(Path(d))]
        self.listed_code = [
            *options.sources, *(p for p in map(Path, options.data) if p in self.code_files)
        ]
        self.data = [Path(d) for d in options.data if not _only_code(Path(d))]
        self.pack_assets = options.pack_assets and options.assets_mode != "none"
        if self.pack_assets and not self.data:
            self.pack_assets = False
            # Reader DLLs of an earlier build that did pack something.
            shutil.rmtree(self.out_dir / "_resources" / "vpk", ignore_errors=True)

        compiler = options.compiler or find_compiler()
        if compiler is None:
            raise CompilerError(NO_COMPILER_MESSAGE)
        self.compiler = compiler
        self.cython = _supported_cython()
        self.python = PythonEnv.detect()

        # collect()
        self.embed_files: "dict[str, Path]" = {}  # module name -> source file
        self.extra_modules: "set[str]" = set()  # embedded, but not imported
        self.lib_plan: "list[tuple[Path, Path]]" = []  # (dest rel, source .py)
        self.data_dirs: "list[Path]" = []  # top-level package dirs to copy data from
        self.ext_libs: "list[tuple[str, Path]]" = []  # (name, binary path)
        self.packages: "list[tuple[Path, str]]" = []  # (dist-info, its entry points)
        self.sys_dirs: "list[Path]" = []
        self.unused_modules: "Sequence[str]" = ()

        # select_main() and prepare()
        self.main_module = ""
        self.own_modules: "list[str]" = []
        self.inputs: "list[str | Path]" = []
        self.obfuscated: "dict[str, str]" = {}  # module name -> its new source
        self.embedded_packages: "list[str]" = []
        self.need_bootstrap = False
        self.vpk_key = options.vpk_key
        self.vpk_tool: "Optional[Path]" = None
        self.serve_dll: "Optional[Path]" = None
        self.unvpk_dll: "Optional[Path]" = None

        # translate() and cythonize()
        self.flat_names: "dict[str, str]" = {}
        self.pyx_files: "dict[str, Path]" = {}
        self.c_files: "dict[str, Path]" = {}
        self.main_c = work  # the C file with main()

        # Names in out_dir an installer has to include besides the exe.
        self.shipped: "list[str]" = []
        self.programs: "list[Path]" = []
        self.has_libs = False

    def note(self, text: str) -> None:
        self.log.append(text)
        print(f"PytoPyx embed: {text}")

    # ------------------------------------------------------------------
    # Dependencies
    # ------------------------------------------------------------------
    def collect(self) -> None:
        """Find the modules to embed and the libraries to ship."""
        self.phase("graph")
        if self.options.auto:
            self._use_graph(self._dependency_info())
        # In manual mode, only the explicitly listed sources are embedded.
        if not self.embed_files:
            self._embed_listed_sources()

    def _dependency_info(self) -> dict:
        """The dependency graph as plain data.

        A prior auto-collection is reused when nothing it depends on changed
        (same entry points / roots / search dirs, every referenced source
        byte-identical, implementation sources untouched).  Not when a fresh
        import manifest is requested, so the dump always reflects the actual
        graph."""
        options = self.options
        scan_sources = list(options.sources)
        if self.pack_assets:
            scan_sources.append(_assets_stub())
        probe = DependencyGraph()
        self.sys_dirs = [
            *map(Path, options.lib_sources),
            *(probe._sys_dirs or probe._default_sys_dirs()),
        ]
        code_key = "".join(f"\0{p}" for p in self.code_files)
        code_key += "\0include" + "\0".join(options.add_libs)
        code_key += installed_signature(self.sys_dirs)
        libs_dir = libsdl.installed_dir()
        if libs_dir is not None:
            self.sys_dirs = [libs_dir, *self.sys_dirs]
        project_dirs = [Path(p) for p in options.project_roots] or None

        if options.cache and options.dump_imports is None:
            info = graph_cached(
                scan_sources, project_dirs, self.sys_dirs, options.skip_libs,
                extra=libsdl.manifest_digest() + code_key,
            )
            if info is not None:
                self.log.append(
                    f"reusing cached dependency graph ({len(info['embed'])} module(s))"
                )
                return info

        graph = self._collect_graph(scan_sources, project_dirs)
        if options.dump_imports is not None:
            _write_imports_manifest(options.dump_imports, graph)
        if graph.errors:
            self._report_unresolved(graph.errors)
        info = graph_to_info(graph, _stdlib_dir(self.sys_dirs))
        if options.cache:
            graph_store(
                scan_sources, project_dirs, self.sys_dirs, options.skip_libs, info,
                extra=libsdl.manifest_digest() + code_key,
            )
        return info

    def _collect_graph(self, scan_sources, project_dirs) -> DependencyGraph:
        """With autodownload, fetch whatever is missing (through the shared
        libs directory) and collect again until nothing new is missing."""
        requested: "set[str]" = set()
        while True:
            graph = DependencyGraph(project_dirs, self.sys_dirs).collect(
                scan_sources,
                skip_libs=self.options.skip_libs,
                extra=self.code_files,
                add_libs=self.options.add_libs,
            )
            missing = {
                e.requirement or libsdl.import_to_dist(e.name) for e in graph.errors
            } - requested
            if not self.options.autodownload or not missing:
                return graph
            requested |= missing
            try:
                installed_now = libsdl.fetch(sorted(missing), verbose=False)
            except libsdl.LibsError as exc:
                installed_now = []
                print(f"PytoPyx libs: auto-fetch skipped: {exc}")
            fresh = libsdl.installed_dir() if installed_now else None
            if fresh is None:
                return graph
            if fresh not in self.sys_dirs:
                self.sys_dirs = [fresh, *self.sys_dirs]

    def _report_unresolved(self, errors) -> None:
        where = ""
        if self.log_path is not None:
            lines = ["PytoPyx embed: unable to auto-resolve these imports:\n"]
            for e in errors:
                imp = f"  (imported by {e.importer})" if e.importer else ""
                lines.append(f"  - {e.name}: {e.reason}{imp}")
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.write_text("\n".join(lines), encoding="utf-8")
            where = f" (see {self.log_path.name})"
        raise CompilerError(
            f"auto-collection found unresolvable imports{where}: "
            + ", ".join(sorted({e.name for e in errors}))
            + _skip_libs_hint(errors)
        )

    def _use_graph(self, info: dict) -> None:
        self.embed_files.update(info["embed"])
        self.extra_modules.update(info["extra"])
        self.lib_plan.extend(info["lib_plan"])
        self.data_dirs.extend(info["data_dirs"])
        self.ext_libs.extend(info["ext_libs"])
        self.packages.extend(info["packages"])
        self.log.extend(info["log_lines"])
        for note in info["notes"]:
            self.note(note)
        options = self.options
        if options.standalone and not options.full_python and sys.platform == "win32":
            self._leave_out_unused(*info["unused"])

    def _leave_out_unused(self, extensions, modules) -> None:
        """Drop the parts of the standard library the program does not use."""
        self.unused_modules = modules
        stdlib = _stdlib_dir(self.sys_dirs)
        self.ext_libs = [e for e in self.ext_libs if e[0] not in extensions]
        self.lib_plan = [
            (rel, src) for rel, src in self.lib_plan
            if stdlib is None or rel.parts[0].split(".")[0] not in modules
            or not src.is_relative_to(stdlib)
        ]
        if extensions or modules:
            self.note("left out, not used by the program: "
                      + ", ".join([*extensions, *modules]))

    def _embed_listed_sources(self) -> None:
        sources = self.options.sources
        roots = [Path(p) for p in self.options.project_roots] or [sources[0].parent]
        self.embed_files = {module_stem(sources[0]): sources[0]}
        for path in sources[1:]:
            self.embed_files.setdefault(module_name(path, roots), path)
        for path in self.code_files:
            name = module_name(path, roots)
            if name not in self.embed_files and parse_file(path)[1] is not None:
                self.embed_files[name] = path
                self.extra_modules.add(name)

    def select_main(self) -> None:
        """Find the entry module and report what goes into the exe."""
        wanted = self.options.main_module
        if wanted is None:
            wanted = module_stem(self.options.sources[0])
        self.main_module = _resolve_main_module(
            wanted, self.options.sources, self.embed_files)
        if self.main_module not in self.embed_files:
            raise CompilerError(
                f"main module {wanted!r} not found in local modules "
                f"(available: {sorted(self.embed_files)}); --main accepts a module "
                "name or the path to a project .py file"
            )
        self.own_modules = sorted(set(self.embed_files) - {"_pytopyx_assets"})
        print(f"PytoPyx embed: modules in the exe ({len(self.own_modules)}): "
              + ", ".join(self.own_modules))
        embedded = {Path(p).resolve() for p in self.embed_files.values()}
        for path in self.code_files:
            if path.resolve() not in embedded:
                print(f"PytoPyx embed: warning: not embedded, not valid Python or "
                      f"its name is taken: {path}")

    # ------------------------------------------------------------------
    # Translation
    # ------------------------------------------------------------------
    def prepare(self) -> None:
        """Obfuscate the sources and add the modules PytoPyx generates."""
        # Report real inputs before adding temporary generated modules.
        self.inputs = [
            *self.embed_files.values(), *self.code_files, *self.data_dirs,
            self.compiler.cc,
            *(path for _, path in self.lib_plan),
            *(path for _, path in self.ext_libs),
        ]
        if self.options.obfuscate:
            self._obfuscate()
        _fill_packages(self.embed_files, self.work)
        self.embedded_packages = sorted(
            {
                prefix
                for name in self.embed_files
                for i in range(1, len(name.split(".")))
                if (prefix := ".".join(name.split(".")[:i])) in self.embed_files
            }
        )
        # Bootstrap is needed when we must teach the interpreter where to find
        # the shipped pure-Python/extension libraries at startup, or when dotted
        # embedded modules need their parent packages turned into real packages
        # (__path__) so submodule imports resolve through the meta path.
        self.need_bootstrap = bool(
            self.lib_plan or self.ext_libs or self.embedded_packages
            or self.pack_assets or self.options.windowed
            or any(b"__file__" in Path(src).read_bytes()
                   for src in self.embed_files.values())
        )
        if self.pack_assets:
            self._add_assets_module()

    def _obfuscate(self) -> None:
        from ...obfuscation import build_sources
        try:
            self.obfuscated = build_sources(
                {name: self.embed_files[name] for name in self.own_modules})
        except (ValueError, SyntaxError, OSError) as exc:
            raise CompilerError(f"Obfuscation failed: {exc}") from exc
        print(f"PytoPyx embed: obfuscated {len(self.obfuscated)} project modules")

    def _add_assets_module(self) -> None:
        """Generate the runtime module of packed assets.

        A small stdlib-only module is embedded next to the app so it can start
        the HTTP asset server (or extract fallback) at runtime and hand the
        frontend a base URL.  It is compiled natively with the key baked in as
        a constant, and with the SHA-256 of the native helpers, which
        :meth:`ship_data` stages into ``_resources\\vpk``."""
        options = self.options
        self.vpk_tool = _resolve_native_tool(options.vpk, "PYTOPYX_VPK", "vpk.dll")
        self.serve_dll = _resolve_native_tool(
            options.assets_dll, "PYTOPYX_SERVE_DLL", "assetsrv.dll")
        self.unvpk_dll = _resolve_native_tool(
            options.vpk_dll, "PYTOPYX_VPK_DLL", "unvpk.dll")
        self.inputs.extend(
            p for p in (self.vpk_tool, self.serve_dll, self.unvpk_dll) if p)
        if not self.vpk_key:
            self.vpk_key = _auto_generate_key()
            self.log.append(
                "auto-generated GPAK v4 key (baked into the exe); pass "
                "--vpk-key to reuse it across rebuilds"
            )
        dll_hashes: "dict[str, str]" = {}
        if self.serve_dll is not None:
            dll_hashes["assetsrv.dll"] = _sha256_file(self.serve_dll)
        if self.unvpk_dll is not None:
            dll_hashes["unvpk.dll"] = _sha256_file(self.unvpk_dll)
        self.embed_files["_pytopyx_assets"] = _write_assets_module(
            self.work, sorted({d.name for d in self.data if d.is_dir()}),
            self.vpk_key, options.assets_mode, dll_hashes=dll_hashes)

    def translate(self) -> None:
        """Write a ``.pyx`` for every embedded module."""
        # Flatten the dotted module name to a globally-unique identifier first
        # (pkg.a.b vs pkg.a_b must not collide): it drives the .pyx/.c/.o file
        # names and the PyInit symbol, which all have to agree per module.
        self.flat_names = _unique_flat_names(list(self.embed_files))
        all_pxds: "dict[str, str]" = {}
        for i, (name, src) in enumerate(self.embed_files.items(), 1):
            details = {} if i > 1 else {
                "inputs": list(map(str, self.inputs)), "modules": self.own_modules}
            self.phase("translate", i, len(self.embed_files), **details)
            result, pxds = self._translate_module(name, src)
            if name in self.embedded_packages:
                # A parent package must already look like a package (have a
                # __path__) while its own __init__ body runs: eager imports
                # like ``from .scenes import ...`` are absolutized by the
                # translator and would otherwise raise "module ... is not a
                # package".  An empty list routes submodule lookups through the
                # meta path where the embedded inittab modules resolve.
                result = _insert_after_header(result, "__path__ = []")
            pyx = self.work / f"{self.flat_names[name]}.pyx"
            pyx.write_text(result, encoding="utf-8")
            self.pyx_files[name] = pyx
            all_pxds.update(pxds)
        _write_pxd_deps(self.work, all_pxds)

    def _translate_module(self, name: str, src: Path) -> "tuple[str, dict]":
        """The ``.pyx`` text of a module and its ``.pxd`` files, from the cache
        when the source and the translator are unchanged."""
        # Packed assets have no real path; otherwise ``__file__`` is one.
        vroot = "/".join([_ASSET_VROOT, *name.split(".")[:-1]]) if self.pack_assets else ""
        is_main = name == self.main_module
        cache = self.options.cache and name not in self.obfuscated
        cached = translate_cached(src, name, vroot, is_main) if cache else None
        if cached is not None:
            return cached
        t = Translator(
            absolutize_relative=True,
            dirname_file_value=vroot or None,
            uncondition_main_guard=is_main,
            # An application must behave exactly as it does in Python.
            trust_annotations=False,
        )
        if name in self.obfuscated:
            t.translate(src, dest=None, source_text=self.obfuscated[name])
        else:
            t.translate(src, dest=None)
        _check_reserved(t, src)
        # Cython derives the PyInit symbol from the .pyx *file stem*, so
        # each module gets an unambiguous flat identifier (``src.main`` ->
        # ``src_main.pyx`` -> ``PyInit_src_main``).  The dotted *import*
        # name is preserved via the bootstrap's PyImport_AppendInittab and
        # the import spec, so relative imports (``from .api import ...``)
        # resolve.
        result, pxds = t.result_source, dict(t.pxd_files)
        if cache:
            translate_store(src, name, vroot, is_main, result, pxds)
        return result, pxds

    # ------------------------------------------------------------------
    # Compilation
    # ------------------------------------------------------------------
    def _flat(self, name: str) -> str:
        return self.flat_names.get(name, name.replace(".", "_"))

    def _in_parallel(self, phase: str, items: list, work_fn) -> list:
        """Run *work_fn* over *items* and report every finished one."""
        self.phase(phase, 0, len(items))
        done = itertools.count(1)

        def run(item):
            result = work_fn(item)
            self.phase(phase, next(done), len(items))
            return result

        return _parallel(items, run, self.options.jobs)

    def cythonize(self) -> None:
        """Generate the C code of every module and of ``main()``."""
        cache = self.options.cache
        # ``cython --embed`` below writes the .c of the entry module, together
        # with main() and the inittab registration.
        entry = _BOOTSTRAP if self.need_bootstrap else self.main_module

        def cythonize_one(name: str) -> Path:
            c_file = self.work / (self.flat_names[name] + ".c")
            _cythonize_cached(self.pyx_files[name], c_file, name, self.cython,
                              (self.work,), cache=cache, flat_map=self.flat_names)
            return c_file

        names = [name for name in self.pyx_files if name != entry]
        c_files = self._in_parallel("cythonize", names, cythonize_one)
        self.c_files.update(zip(names, c_files))

        if self.need_bootstrap:
            self.pyx_files = {_BOOTSTRAP: self._write_bootstrap(), **self.pyx_files}
        main_c = self.work / (self._flat(entry) + ".c")
        _cython_embed_cached(
            modules=list(self.pyx_files),
            embed_into=entry,
            pyx_file=self.pyx_files[entry],
            output_c=main_c,
            cython_version=self.cython,
            include_dirs=(self.work,),
            cache=cache,
            flat_map=self.flat_names,
        )
        self.c_files[entry] = main_c
        self.main_c = main_c

    def _write_bootstrap(self) -> Path:
        return _write_bootstrap_pyx(
            self.work, self.main_module,
            # Code nobody imports must not run at startup.
            [p for p in self.embedded_packages if p not in self.extra_modules],
            assets_shim=self.pack_assets, windowed=self.options.windowed,
            files={
                name: name.replace(".", "/")
                + ("/__init__.py" if Path(src).name == "__init__.py" else ".py")
                for name, src in self.embed_files.items()
            },
        )

    def compile(self) -> "List[Path]":
        """Compile the C code of every module to an object file."""
        def compile_one(name: str) -> Path:
            obj = self.work / (self._flat(name) + ".o")
            _compile_c_to_obj_cached(self.compiler, self.c_files[name], obj,
                                     self.python, (self.work,), cache=self.options.cache)
            return obj

        return self._in_parallel("compile", list(self.pyx_files), compile_one)

    def link(self, obj_files: "List[Path]") -> None:
        self.phase("link")
        stem = self.options.exe_name or self.main_module
        exe_path = self.out_dir / (stem + (".exe" if sys.platform == "win32" else ""))
        # Linked elsewhere first: a failed build keeps the previous program.
        linked = self.work / "link" / exe_path.name
        linked.parent.mkdir()
        _link_embed_cached(
            self.compiler, self.main_c, obj_files, linked, self.python,
            windowed=self.options.windowed, cache=self.options.cache,
        )
        if not linked.is_file():
            raise CompilerError(f"build finished but {exe_path} was not produced")
        try:
            shutil.copy2(linked, exe_path)
        except PermissionError as exc:
            raise CompilerError(f"cannot replace {exe_path}: close the program first") from exc
        self.programs.append(exe_path)

    # ------------------------------------------------------------------
    # Files next to the exe
    # ------------------------------------------------------------------
    def ship_runtime(self) -> None:
        """Copy the Python DLL and, for a standalone program, the rest of the
        Python runtime."""
        py, out_dir = self.python, self.out_dir
        if py.dll and py.dll.is_file():
            shutil.copy2(py.dll, out_dir / py.dll.name)
            # Extensions built for the stable ABI are linked to this one.
            for folder in (py.dll.parent, Path(py.base)):
                if (folder / "python3.dll").is_file():
                    shutil.copy2(folder / "python3.dll", out_dir)
                    self.shipped.append("python3.dll")
                    break
        if sys.platform == "win32":
            self.shipped += ship_vc_runtime(out_dir, py)
        stdlib = _stdlib_dir(self.sys_dirs)
        standalone = self.options.standalone and self.options.auto
        if standalone and stdlib is None:
            print("PytoPyx embed: no standard library sources found; the exe will "
                  "need an installed Python")
        if standalone and stdlib is not None and sys.platform == "win32":
            self.phase("runtime")
            self.shipped += ship_python_runtime(
                out_dir, py, stdlib, cache=self.options.cache, unused=self.unused_modules)
            self.lib_plan, self.data_dirs = without_stdlib(
                out_dir / f"{py.pyname}.zip", stdlib, self.lib_plan, self.data_dirs)
            if any(name == "_tkinter" for name, _ in self.ext_libs) and ship_tcl(out_dir, py):
                self.shipped.append("tcl")
        else:
            # A path file left by an earlier build would cut off the system Python.
            (out_dir / f"{py.pyname}._pth").unlink(missing_ok=True)
        if sys.platform == "win32":
            self._ship_external_dlls()

    def _ship_external_dlls(self) -> None:
        dlls, modules = external_dlls(self.data_dirs)
        planned = {rel for rel, _ in self.lib_plan}
        self.lib_plan.extend(m for m in modules if m[0] not in planned)
        for rel, dll in dlls:
            (self.out_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dll, self.out_dir / rel)
            self.log.append(f"shipped external DLL: {rel}")
        if dlls:
            self.shipped.append("share")

    def ship_libraries(self) -> None:
        """Ship the auto-collected pure-Python libraries as bytecode and any
        C extensions natively (with their native DLL dependencies), reproducing
        their package layout under ``_libs/``."""
        self.has_libs = bool(self.lib_plan or self.ext_libs)
        libs_dir = self.out_dir / "_libs"
        if self.options.auto and libs_dir.exists():
            # The whole directory is generated; drop stale bytecode from an
            # earlier build (different graph -> different module set).
            shutil.rmtree(libs_dir)
        if not self.has_libs:
            return
        self.phase("ship")
        libs_dir.mkdir(parents=True, exist_ok=True)
        if self.lib_plan:
            _write_lib_module_plan(libs_dir, self.lib_plan, cache=self.options.cache)
            for pkg_dir in self.data_dirs:
                _copy_package_data(libs_dir, pkg_dir)
        if self.ext_libs:
            self.log.append("native DLL resolution:")
            for name, binpath in self.ext_libs:
                nativeio.copy_with_dependencies(
                    libs_dir, name, binpath, self.python.base, self.log.append
                )
        _copy_package_info(libs_dir, self.packages)

    def ship_data(self) -> None:
        """Bundle extra non-Python assets (frontends, configs, ...).

        Without ``--pack-assets`` each path is copied as-is preserving its
        top-level name.  With it, every *directory* is archived into a GPAK v4
        pak under ``_resources\\`` (entries stored with the "<stem>/" prefix so
        assetsrv's exact full-path routing resolves them) and the reader DLLs
        are shipped hidden in ``_resources\\vpk\\``."""
        self.phase("data")
        _remove_copied_code(self.out_dir, self.listed_code)
        for d in self.data:
            if not d.exists():
                raise CompilerError(f"data path not found: {d}")
        if self.pack_assets:
            self._check_asset_tools()
            self._remove_old_assets()
            self._pack_data()
            self._ship_asset_readers()
        else:
            self._copy_data()

    def _copy_data(self) -> None:
        for src in self.data:
            dest = self.out_dir / src.name
            if src.is_dir():
                _copy_data_dir(src, dest)
            else:
                shutil.copy2(src, dest)
            self.log.append(f"bundled data: {src} -> {dest}")

    def _check_asset_tools(self) -> None:
        if self.vpk_tool is None:
            raise CompilerError(
                "vpk.dll not found; build it in the Rust workspace (cargo "
                "build --release -p vpkpack) or pass --vpk / PYTOPYX_VPK"
            )
        if self.options.assets_mode == "serve" and self.serve_dll is None:
            raise CompilerError(
                "assetsrv.dll not found for --assets-mode serve; build it or pass "
                "--assets-dll / PYTOPYX_SERVE_DLL"
            )
        if self.options.assets_mode == "extract" and self.unvpk_dll is None:
            raise CompilerError(
                "unvpk.dll not found for --assets-mode extract; build it or pass "
                "--vpk-dll / PYTOPYX_VPK_DLL"
            )

    def _remove_old_assets(self) -> None:
        """Stale archives/DLLs from an earlier build are regenerated, as are
        any plain copies at the output root (a pre-assets build left those)."""
        resources_dir = self.out_dir / "_resources"
        if resources_dir.exists():
            for old in resources_dir.rglob("*.pak"):
                old.unlink()
            for folder in list(resources_dir.iterdir()):
                if folder.is_dir():
                    shutil.rmtree(folder)
        for d in self.data:
            stale = self.out_dir / d.name
            if stale.is_dir():
                shutil.rmtree(stale)

    def _pack_data(self) -> None:
        resources_dir = self.out_dir / "_resources"
        level = self.options.vpk_level
        seen: "set[str]" = set()
        for src in self.data:
            if not src.is_dir():
                resources_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, resources_dir / src.name)
                self.log.append(f"bundled data (unpacked, files are not paked): {src}")
                continue
            stem = src.name
            if stem in seen:
                raise CompilerError(
                    f"--data {stem!r} appears twice under --pack-assets; "
                    "asset stems must be unique"
                )
            seen.add(stem)
            pak_path = resources_dir / stem / f"{stem}.pak"
            _pack_data_dir(self.work, src, pak_path, self.vpk_tool,
                           _derive_vpk_key(self.vpk_key), level)
            self.log.append(
                f"packed data: {src} -> {pak_path} (GPAK v4, zstd level {level})")

    def _ship_asset_readers(self) -> None:
        vpk_dir = self.out_dir / "_resources" / "vpk"
        vpk_dir.mkdir(parents=True, exist_ok=True)
        if self.serve_dll is not None:
            shutil.copy2(self.serve_dll, vpk_dir / "assetsrv.dll")
        if self.unvpk_dll is not None:
            shutil.copy2(self.unvpk_dll, vpk_dir / "unvpk.dll")
        if not self.options.vpk_no_hidden:
            _set_hidden_attributes(vpk_dir)
            self.log.append("hid _resources\\vpk (FILE_ATTRIBUTE_HIDDEN|SYSTEM)")
        self.log.append(
            "packed output ships only archives (_resources\\<stem>\\<stem>.pak); "
            "unpacked --data copies are never written"
        )

    def prune(self) -> None:
        """Remove empty folders from what this build generated."""
        out_dir = self.out_dir
        data_dirs = [d for d in self.data if d.is_dir()]
        generated = [out_dir / "_libs"] if self.has_libs else []
        if self.pack_assets:
            generated.append(out_dir / "_resources")
        else:
            generated.extend(out_dir / d.name for d in data_dirs)
        generated.extend(out_dir / name for name in self.shipped if (out_dir / name).is_dir())
        originals = [d.resolve() for d in data_dirs]
        for folder in generated:
            if folder.parent != out_dir or folder.name in ("", ".", ".."):
                continue
            target = folder.resolve()
            if any(target.is_relative_to(src) or src.is_relative_to(target) for src in originals):
                continue
            _prune_empty(folder)

    def make_installer(self) -> None:
        out_dir = self.out_dir
        if self.options.setup_iss is not None:
            custom = Path(self.options.setup_iss)
            if not custom.is_file():
                raise CompilerError(f"custom installer script not found: {custom}")
            script_text = custom.read_text(encoding="utf-8")
            (out_dir / "setup.iss").write_text(script_text, encoding="utf-8")
            if self.log:
                self.log.append(f"using custom installer script: {custom.name}")
        else:
            if not self.pack_assets:
                self.shipped += [d.name for d in self.data]
            shipped = [name for name in self.shipped if (out_dir / name).exists()]
            _write_installer_script(out_dir, self.programs[0].name, shipped)
        earlier = {p: p.stat().st_mtime_ns for p in out_dir.glob("*.exe")}
        setup = _run_installer(out_dir)
        if setup is not None and setup.stat().st_mtime_ns != earlier.get(setup):
            self.programs.append(setup)

    def finish(self) -> None:
        """Write the log and print where the time of the build went."""
        self.phase("done")
        summary = self.phase.summary()
        print(summary)
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.log_path.write_text(
                "\n".join([*self.log, summary]) + "\n", encoding="utf-8")
