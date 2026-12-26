"""Recursive module auto-collection for ``build_embed``.

``DependencyGraph`` walks the ``import`` statements of a set of entry-point
modules (statically, via ``ast`` -- it never executes module code) and
classifies every dependency so ``build_embed`` knows how to ship it:

* ``"local"``  -- a ``.py`` module belonging to the user's project.  These
  are translated with Cython and embedded into the executable.
* ``"stdlib"`` -- a module found under ``sys.prefix`` (the standard library
  and installed packages).  Pure-Python ones are copied as bytecode into
  ``_libs/``; C extensions are queued for native copying.

Cycle detection is handled with a visited-set; unresolved imports (cyclic,
non-existent, or a likely typo) are collected as errors and surfaced to the
caller (which writes them to a ``.log`` and raises).
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set

from pytopyx.imports import find_module_file, parse_file, resolve_relative, walk_path
from pytopyx.proc import NO_WINDOW

_EXT_SUFFIXES = (".pyd", ".so", ".dylib")

_builtin_cache: Set[str] = set()

# Directories that only exist for running test suites.  Modules living under
# any of these (in site-packages / stdlib) are never needed at runtime, and
# shipping them drags in whole test harnesses (``unittest``'s ``test.support``,
# ``gevent.testing``, ...).  Mirrors Nuitka's anti-bloat handling of
# ``test.*``-style modules.
_TEST_DIR_NAMES = {"test", "tests", "testing", "_testing", "__tests__"}

# pywebview ships one backend per OS; only the current platform's backends
# (plus the shared win32 helpers) can possibly be imported at runtime.  This
# mirrors Nuitka's ``PywebViewPlugin.onModuleEncounter`` platform filter.
_WEBVIEW_PLATFORMS = {
    "win32": {"winforms", "edgechromium", "edgehtml", "mshtml", "cef", "win32"},
    "darwin": {"cocoa"},
    "linux": {"gtk", "cef"},
    "freebsd": {"gtk", "cef"},
}

# Module-name prefixes that are only ever needed when the app opts in at
# runtime.  They are pruned ONLY when reached through a lazy/optional import
# (tolerant edge) -- a hard top-level ``import`` always wins and the module is
# shipped.  Mirrors Nuitka's anti-bloat entries:
#   * optional web/server stacks pulled in lazily by real deps (bottle ->
#     gevent/Jinja2, pywebview -> tornado);
#   * build/compile-only toolchains (cffi -> setuptools shims) that translate
#     nothing at run time;
#   * dev/pydoc machinery nobody calls in production.
_TOLERANT_ANTI_BLOAT = {
    "numpy",
    "numpy.lib",
    "numpy.core",
    "OpenGL",
    "OpenGL_accelerate",
    "jinja2",
    "markupsafe",
    "gevent",
    "greenlet",
    "tornado",
    "psutil",
    "zope",
    "setuptools",
    "pkg_resources",
    "_distutils_hack",
    "cffi.setuptools_ext",
    "cffi.recompiler",
    "cffi.verifier",
    "cffi._shimmed_dist_utils",
    "pydoc",
    "pydoc_data",
    "doctest",
    "unittest",
    "pdb",
}

# Notebook and test tools that libraries use only when they already run inside
# one.  Unlike the names above they are kept if a library imports them at the
# top of a module, that is, if it cannot load without them.
_DEV_TOOLS = {"IPython", "ipykernel", "pytest", "_pytest"}

# Bridges to a GUI toolkit that only matter to a program that uses the toolkit,
# and such a program imports it itself: importing module -> toolkits.
_TOOLKIT_BRIDGES = {
    "PIL.ImageQt": {"PyQt5", "PyQt6", "PySide2", "PySide6"},
}

# stdlib dotted names that are runtime aliases to real modules and therefore
# have no ``<pkg>/<sub>.py`` file on disk: ``os.path`` is ``ntpath`` /
# ``posixpath`` injected by ``os``, ``collections.abc`` lost its file in 3.14.
# These are always available and never an auto-collection error.
_STDLIB_ALIASES = {"os.path", "collections.abc"}

_host_site_cache: "dict[tuple, list]" = {}


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _py_launcher_site() -> "Optional[Path]":
    """Path to the site-packages of the *host* Python that matches the
    current major.minor, found via the Windows ``py`` launcher.

    The embedded build tool ships its own stdlib but deliberately no
    ``site-packages``; third-party imports like pythonnet/webview are then
    unresolvable even though the machine has Python with those packages
    installed.  Preferring the host interpreter with the same ABI keeps the
    resolved packages compatible with the embedded one.
    """
    minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    try:
        proc = subprocess.run(
            ["py", f"-{minor}", "-c",
             "import sysconfig;print(sysconfig.get_paths()['purelib'])"],
            capture_output=True,
            text=True,
            timeout=5.0,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    path = Path(proc.stdout.strip())
    return path if path.is_dir() else None


def _known_locations() -> "List[Path]":
    """Well-known per-user and machine-wide Python install roots on win32."""
    if sys.platform != "win32":
        return []
    roots: "list[Path]" = []
    for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env)
        if base:
            programs = Path(base) / "Programs" / "Python"
            roots.append(programs)
            roots.append(Path(base))
    # Program Files contains "Python312" directly; ProgramData only for
    # machine-wide numpy/etc.  XYZ is enough; de-duplicated later.
    found: "list[Path]" = []
    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.name.lower().startswith("python"):
                continue
            sp = child / "Lib" / "site-packages"
            if sp.is_dir():
                found.append(sp)
    return found


def _host_site_packages() -> "List[Path]":
    """Directories hosting third-party packages installed on the host
    machine, used to resolve imports the embedded tool itself does not ship.

    Search order:
      1. ``PYTOPYX_SITE`` (explicit list, ``os.pathsep``-separated);
      2. the ``py``-launcher site-packages for the current major.minor;
      3. well-known install locations.

    Disabled entirely by setting ``PYTOPYX_NO_HOST_SITE=1`` (e.g. for a
    hermetic build that must fail on missing packages instead of silently
    picking up a host interpreter of an unexpected version).
    """
    if _env_flag("PYTOPYX_NO_HOST_SITE"):
        return []
    site_env = os.environ.get("PYTOPYX_SITE", "").strip()
    key = (site_env, _env_flag("PYTOPYX_NO_HOST_SITE"))
    cached = _host_site_cache.get(key)
    if cached is not None:
        return list(cached)
    dirs: "list[Path]" = []
    if site_env:
        dirs = [Path(p) for p in site_env.split(os.pathsep) if Path(p).is_dir()]
    else:
        launcher = _py_launcher_site()
        if launcher is not None:
            dirs.append(launcher)
        for known in _known_locations():
            if known not in dirs:
                dirs.append(known)
    _host_site_cache[key] = list(dirs)
    return list(dirs)


def _default_skip(name: str, path: "Optional[Path]") -> "Optional[str]":
    """Built-in heuristic skips for non-local modules (mirrors Nuitka's
    anti-bloat / platform plugins).  Returns a reason string or None."""
    if name.startswith("webview.platforms."):
        parts = name.split(".")
        if len(parts) >= 3:
            backend = parts[2]
            allowed = _WEBVIEW_PLATFORMS.get(sys.platform)
            if allowed is not None and backend not in allowed:
                return f"webview backend {backend!r} not used on {sys.platform}"
    return None


def _imports_at_top(node: "ModuleNode", package: str) -> bool:
    """Does *node* import *package* unconditionally when it is loaded?"""
    for stmt in node.tree.body if node.tree is not None else ():
        if isinstance(stmt, ast.Import):
            names = [alias.name for alias in stmt.names]
        elif isinstance(stmt, ast.ImportFrom) and not stmt.level:
            names = [stmt.module or ""]
        else:
            continue
        if any(name.split(".")[0] == package for name in names):
            return True
    return False


def _under_test_tree(path: Path) -> bool:
    """True when the module lives under a ``test*`` directory."""
    for part in path.parts:
        if part in _TEST_DIR_NAMES:
            return True
    return False


def _builtin_names() -> "Set[str]":
    """Cached set of module names compiled into the interpreter."""
    if not _builtin_cache:
        _builtin_cache.update(getattr(sys, "builtin_module_names", ()))
        # Some of these are the *base* for dotted built-ins; top-level match
        # is sufficient for classification.
    return _builtin_cache


def module_name(path: Path, roots: "Sequence[Path]") -> str:
    """Dotted name *path* is imported by: ``<root>/game/save.py`` is
    ``game.save``.  Outside of every root the enclosing packages count."""
    path = path.absolute()
    for root in roots:
        try:
            parts = path.relative_to(root.absolute()).with_suffix("").parts
        except ValueError:
            continue
        if len(parts) > 1 and parts[-1] == "__init__":
            parts = parts[:-1]
        if all(part.isidentifier() for part in parts):
            return ".".join(parts)
    parts = (path.stem,)
    folder = path.parent
    if path.stem == "__init__":
        parts, folder = (folder.name,), folder.parent
    while (folder / "__init__.py").is_file() and folder.name.isidentifier():
        parts = (folder.name, *parts)
        folder = folder.parent
    return ".".join(parts)


@dataclass
class ModuleNode:
    """One module discovered during auto-collection."""

    # Dotted module name, e.g. ``"pkg.sub.mod"``.
    name: str
    # One of: "local", "stdlib", "third-party".
    kind: str
    # Absolute path to the module (source or binary), if found.
    path: Optional[Path] = None
    # True for pure-Python ``.py`` files, False for C extensions.
    pure_python: bool = True
    # For package roots: the directory that holds ``__init__.py``.
    pkg_dir: Optional[Path] = None
    # Parsed AST for pure-Python modules (used for transitive walking).
    tree: Optional[ast.Module] = None
    # Resolved dotted imports, as recorded by ``_scan_imports`` while walking.
    strict_imports: "Set[str]" = field(default_factory=set)
    tolerant_imports: "Set[str]" = field(default_factory=set)
    # True when this module was reached only through a lazy/optional import
    # (function body, try/if block).  Its own imports are then treated as
    # optional too: unresolved ones are shipped-or-skipped, never fatal.
    tolerant: bool = False
    # Embedded because the user added the file, not because it is imported.
    extra: bool = False


@dataclass
class DepError:
    """An import that could not be auto-resolved."""

    name: str
    reason: str
    importer: Optional[str] = None


@dataclass
class Graph:
    """Result of a dependency walk."""

    nodes: "Dict[str, ModuleNode]" = field(default_factory=dict)
    errors: "List[DepError]" = field(default_factory=list)
    skips: "List[tuple[str, str, Optional[str]]]" = field(default_factory=list)
    # ``__init__.py`` files auto-synthesized by the universal-package fixup.
    created_inits: "List[Path]" = field(default_factory=list)

    @property
    def locals(self) -> "List[ModuleNode]":
        return [n for n in self.nodes.values() if n.kind == "local"]

    @property
    def ext_libs(self) -> "List[ModuleNode]":
        """Non-local C extensions (``.pyd``/``.so``)."""
        return [
            n
            for n in self.nodes.values()
            if n.kind != "local" and not n.pure_python
        ]

    @property
    def pure_libs(self) -> "List[ModuleNode]":
        """Non-local pure-Python modules to copy as bytecode."""
        return [
            n
            for n in self.nodes.values()
            if n.kind != "local" and n.pure_python and n.path is not None
        ]

    def to_manifest(self) -> "dict":
        """Serialize the resolution to a JSON-friendly manifest.

        Intended for ``ptp embed --dump-imports imports.json``: an exact,
        human-readable snapshot of what PytoPyx resolved for every module
        (project, stdlib, third-party), including which imports were lazy and
        which could not be resolved.  Useful when an import graph is "not
        what it should be" (e.g. an asset loaded via ``__file__`` instead of
        an import, or a package with a missing ``__init__.py``)."""
        modules = []
        for name in sorted(self.nodes):
            n = self.nodes[name]
            modules.append(
                {
                    "name": name,
                    "kind": n.kind,
                    "pure_python": n.pure_python,
                    "path": str(n.path) if n.path else None,
                    "strict_imports": sorted(n.strict_imports),
                    "tolerant_imports": sorted(n.tolerant_imports),
                }
            )
        return {
            "modules": modules,
            "errors": [
                {
                    "name": e.name,
                    "reason": e.reason,
                    "importer": e.importer,
                }
                for e in self.errors
            ],
            "skips": [
                [name, reason, importer] for name, reason, importer in self.skips
            ],
            "created_inits": [str(p) for p in self.created_inits],
        }


class DependencyGraph:
    """Recursively collect everything a set of entry points imports."""

    def __init__(
        self,
        project_dirs: "Sequence[str | Path] | None" = None,
        sys_dirs: "Sequence[str | Path] | None" = None,
    ) -> None:
        self._project_dirs: List[Path] = (
            [Path(d) for d in project_dirs] if project_dirs else []
        )
        self._sys_dirs: Optional[List[Path]] = (
            [Path(d) for d in sys_dirs] if sys_dirs is not None else None
        )
        self._nodes: Dict[str, ModuleNode] = {}
        self._errors: List[DepError] = []
        self._skips: List[tuple[str, str, Optional[str]]] = []
        self._created_inits: List[Path] = []
        self._listdir_cache: Dict[Path, List[str]] = {}
        self._listing_set: Dict[Path, Set[str]] = {}
        self._dir_stems: Dict[Path, Dict[str, List[str]]] = {}
        self._stat_cache: Dict[Path, bool] = {}
        self._listed: Dict[str, Path] = {}

    # ------------------------------------------------------------------
    # Public entry
    # ------------------------------------------------------------------
    def collect(
        self,
        entries: "Sequence[str | Path]",
        skip_libs: "Sequence[str] | None" = None,
        skip_test_trees: bool = True,
        on_progress: "Optional[Callable[[int, int], None]]" = None,
        extra: "Sequence[str | Path]" = (),
    ) -> Graph:
        """Walk *entries* and all their transitive imports.

        ``skip_libs`` is a sequence of module-name prefixes (e.g. ``"tornado"``
        or ``"gevent.libev"``) that are excluded from the graph entirely --
        neither shipped nor expanded.  ``skip_test_trees`` prunes any
        stdlib/site-packages module that lives under a ``test*`` directory,
        mirroring Nuitka's anti-bloat ``test.*`` handling.

        ``on_progress``, when given, is called periodically as ``(scanned,
        discovered)`` -- the number of modules whose imports have been walked
        and the total number of nodes known so far.  It lets a caller (e.g.
        the GUI) report live progress while the walk runs instead of freezing
        on a silent phase.  It is throttled internally so a large graph does
        not spam the sink.

        ``extra`` lists project files to embed even if nothing imports them.
        What they import themselves is optional.

        Returns a :class:`Graph` whose ``nodes`` (by dotted name), ``errors``
        and ``skips`` describe what was found.
        """
        entry_paths = [Path(e) for e in entries]
        self._skip_libs = tuple(
            p.strip() for p in (skip_libs or ()) if p and p.strip()
        )
        self._skip_test_trees = skip_test_trees

        if not self._project_dirs:
            # Default project search roots: the first entry's directory plus
            # its parent.  The parent lets dotted local packages resolve from
            # the project root (e.g. an entry at ``pkg/user.py`` importing
            # ``pkg.helpers``), mirroring ModuleResolver's search behaviour.
            first_parent = entry_paths[0].parent
            self._project_dirs = [first_parent]
            if first_parent.parent != first_parent:
                self._project_dirs.append(first_parent.parent)

        if self._sys_dirs is None:
            self._sys_dirs = self._default_sys_dirs()

        # Seed with the entry modules (always local).
        for i, ep in enumerate(entry_paths):
            self._adopt_local(ep, entry=i == 0)

        # Worklist: keep walking any pure-Python module (local or not) whose
        # imports have not yet been scanned.  Expands transitively through
        # installed pure-Python packages (e.g. flask -> its own deps).
        scanned: Set[str] = set()
        _steps = [0]

        def maybe_report() -> None:
            if on_progress is None:
                return
            _steps[0] += 1
            if _steps[0] % 25 == 0:
                on_progress(len(scanned), len(self._nodes))

        def process_worklist(worklist: "List[str]") -> None:
            while worklist:
                name = worklist.pop()
                if name in scanned:
                    continue
                scanned.add(name)
                node = self._nodes[name]
                strict, tolerant = self._scan_imports(node)
                node.strict_imports = strict
                node.tolerant_imports = tolerant
                node_tolerant = node.tolerant
                # Sorted: the first import that reaches a module decides how it
                # is treated, so a set's random order gave random results.
                for child in sorted(strict | tolerant):
                    known = self._nodes.get(child)
                    if known is not None:
                        if known.kind != "local":
                            if child in tolerant:
                                known.tolerant = True
                        elif known.tolerant and child in strict:
                            # First reached lazily: its imports are not
                            # optional after all.
                            known.tolerant = False
                            scanned.discard(child)
                            worklist.append(child)
                        continue
                    cnode = self._classify(
                        child, node, tolerant=child in tolerant or node_tolerant
                    )
                    if cnode is None:
                        continue
                    reason = self._skip_reason(
                        child,
                        cnode,
                        node,
                        via_tolerant=node_tolerant or child in tolerant,
                    )
                    if reason is not None:
                        self._skips.append((child, reason, node.name))
                        continue
                    cnode.tolerant = (
                        cnode.tolerant or child in tolerant or node_tolerant
                    )
                    self._nodes[child] = cnode
                    if cnode.kind == "local":
                        worklist.extend(
                            self._adopt_local_parents(child)
                        )
                    if cnode.tree is not None:
                        worklist.append(child)
                maybe_report()

        process_worklist([n.name for n in self._nodes.values() if n.tree is not None])

        for path in map(Path, extra):
            name = module_name(path, self._project_dirs)
            if name in self._nodes:
                continue
            _, tree = parse_file(path)
            if tree is None:
                self._skips.append((name, "not valid Python", None))
                continue
            self._nodes[name] = ModuleNode(
                name=name, kind="local", path=path, tree=tree,
                tolerant=True, extra=True)
            process_worklist([name])

        # A parent package is only ever created as a side effect of adopting
        # one of its children, so it may never enter the worklist above (its
        # imports are then never scanned).  Register missing ancestors and
        # keep scanning until nothing new appears -- the final ``animation``
        # node from ``_adopt_local_parents("animation.util")`` is exactly such
        # a case and must still contribute ``animation.scenes`` etc.
        while True:
            fresh = list(self._adopt_local_parents())
            fresh = [n for n in fresh if self._nodes[n].tree is not None]
            if not fresh:
                break
            process_worklist(fresh)

        return Graph(
            nodes=self._nodes,
            errors=list(self._errors),
            skips=list(self._skips),
            created_inits=list(self._created_inits),
        )

    def _is_package_attr(self, name: str, importer: ModuleNode) -> bool:
        """``from . import ZipFile`` names a class of the package, not a
        submodule: is *name* something the package's ``__init__`` defines?"""
        if importer.path is None:
            return False
        parent, _, attr = name.rpartition(".")
        init = importer.path.parent / "__init__.py"
        if not parent or parent.rpartition(".")[2] != init.parent.name:
            return False
        _, tree = parse_file(init)
        for node in ast.walk(tree) if tree is not None else ():
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                if node.name in (attr, "__getattr__"):
                    return True
            elif isinstance(node, ast.Name):
                if node.id == attr and isinstance(node.ctx, ast.Store):
                    return True
            elif isinstance(node, ast.alias):
                if (node.asname or node.name.split(".")[0]) in (attr, "*"):
                    return True
        return False

    def _in_skip_libs(self, name: str) -> bool:
        return any(name == prefix or name.startswith(prefix + ".")
                   for prefix in self._skip_libs)

    def _skip_reason(
        self,
        name: str,
        node: ModuleNode,
        importer: ModuleNode,
        via_tolerant: bool = False,
    ) -> "Optional[str]":
        """Return a human-readable reason when *node* should be pruned, else
        None.  Local project modules are never pruned."""
        if node.kind == "local":
            return None
        if self._in_skip_libs(name):
            return "excluded via --skip-libs"
        reason = _default_skip(name, node.path)
        if reason is not None:
            return reason
        # What the project itself imports in a function is there to be used.
        if via_tolerant and importer.kind != "local":
            for prefix in _TOLERANT_ANTI_BLOAT:
                if name == prefix or name.startswith(prefix + "."):
                    return f"lazy/optional anti-bloat (needed only when used)"
        top = name.split(".")[0]
        if importer.kind != "local" and importer.name.split(".")[0] != top:
            if top in _DEV_TOOLS and not _imports_at_top(importer, top):
                return "development tool, optional for the library"
            if top in _TOOLKIT_BRIDGES.get(importer.name, ()):
                return "GUI toolkit the program does not import"
        if self._skip_test_trees and node.path is not None and _under_test_tree(
            node.path
        ):
            return "test/tests tree"
        return None

    # ------------------------------------------------------------------
    # Walking internals
    # ------------------------------------------------------------------
    def _adopt_local(self, path: Path, entry: bool = False) -> None:
        """Register a listed source as a local module node.  The entry point
        is a script and goes by its bare name."""
        name = path.stem if entry else module_name(path, self._project_dirs)
        self._listed.setdefault(path.stem, path)
        res = ModuleNode(
            name=name,
            kind="local",
            path=path,
            pure_python=path.suffix in (".py",),
        )
        _, res.tree = parse_file(path)
        self._nodes[name] = res

    def _scan_imports(self, node: ModuleNode) -> "tuple[Set[str], Set[str]]":
        """Return ``(strict, tolerant)`` sets of imported dotted names.

        ``strict`` holds imports that appear at the true top level of a
        module (``node.tree.body``) when that module was itself reached via a
        hard import; ``tolerant`` holds everything else -- imports nested in
        ``if``/``try``/function bodies, and all imports of nodes that were
        only reached lazily.  Many libraries (pythonnet's ``clr_loader``,
        pywebview, ``cffi``) import platform/optional dependencies lazily or
        guarded; a faithful runtime must ship what is resolvable, and
        unresolvable lazy imports (environment / platform specific) must not
        fail the build.
        """
        if node.tree is None:
            return set(), set()
        strict: Set[str] = set()
        tolerant: Set[str] = set()

        def handle(stmt: ast.stmt, top: bool) -> None:
            target = strict if top else tolerant
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name:
                        target.add(alias.name)
            elif isinstance(stmt, ast.ImportFrom):
                level = stmt.level or 0
                if stmt.module:
                    real = (
                        resolve_relative(stmt.module, level, node.path)
                        if level
                        else stmt.module
                    )
                    if real:
                        target.add(real)
                    if real:
                        # ``from json import scanner`` may mean member access on
                        # the package OR its submodule; a submodule only ever
                        # imported this way (json/scanner) must still ship.
                        # Same for relative form ``from .scenes import intro``:
                        # ``intro`` may be an attribute exported by the package
                        # __init__ or a submodule (scenes/intro.py), which still
                        # has to be embedded.  Candidate names are kept
                        # tolerant: plain attributes (``from os import path``,
                        # ``from .util import show_text``) resolve to a skipped
                        # non-existent file instead of a hard error.
                        for alias in stmt.names:
                            if alias.name and alias.name != "*":
                                tolerant.add(f"{real}.{alias.name}")
                elif level > 0:
                    # ``from . import model`` has no ``module``; each imported
                    # name is a sibling submodule of the parent package.
                    base = resolve_relative("", level, node.path)
                    if base:
                        for alias in stmt.names:
                            target.add(f"{base}.{alias.name}")

        top_ids = {id(s) for s in node.tree.body}
        for stmt in node.tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                handle(stmt, not node.tolerant)
        for stmt in ast.walk(node.tree):
            if id(stmt) in top_ids:
                continue
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                handle(stmt, False)
        return strict, tolerant

    def _adopt_local_parents(self, name: "str | None" = None) -> "List[str]":
        """Register the parent packages of every local module.

        Importing ``pkg.sub`` first imports ``pkg``, so a local module with a
        dotted name is only resolvable at runtime when each ancestor package
        is embedded too (Python's parent lookup).  For example, an entry at
        ``pkg/user.py`` importing ``pkg.helpers`` produces local nodes
        ``pkg.user`` / ``pkg.helpers`` -- this adds ``pkg`` itself.

        When *name* is given only that module's ancestors are considered
        (used while the graph is still growing); otherwise every node is
        checked (final pass).  Parents that do not resolve to a file on disk
        (e.g. already-covered ancestor dirs) are silently skipped.

        Returns the dotted names of the ancestors newly registered, so the
        caller can enqueue them for import scanning.
        """
        added: List[str] = []
        candidates = [name] if name is not None else list(self._nodes)
        for full in candidates:
            node = self._nodes.get(full)
            if node is None or node.kind != "local":
                continue
            parts = full.split(".")
            for i in range(1, len(parts)):
                prefix = ".".join(parts[:i])
                if prefix in self._nodes:
                    continue
                parent_path, parent_tree = find_module_file(
                    prefix, self._project_dirs)
                if parent_path is None:
                    continue
                self._nodes[prefix] = self._mk(
                    prefix, "local", parent_path, pure=True, tree=parent_tree
                )
                added.append(prefix)
        return added

    def _classify(
        self, name: str, importer: Optional[ModuleNode], tolerant: bool = False
    ) -> Optional[ModuleNode]:
        """Resolve and classify a single dotted module name.  Returns None
        and records an error when the module cannot be resolved (unless
        *tolerant* -- a lazy/optional import that may legitimately be missing
        on this platform)."""
        # 1) Local project module.
        local_path, local_tree = self._find_local(name)
        if local_path is not None:
            return self._mk(name, "local", local_path, pure=True, tree=local_tree)
        # A listed source in a subfolder that the program puts on sys.path.
        if name in self._listed:
            return self._mk(name, "local", self._listed[name], pure=True)

        # 2) C-extension (``.pyd``/``.so``) in stdlib / site-packages.
        ext = self._find_extension(name)
        if ext is not None:
            return self._mk(name, self._sys_kind(name), ext, pure=False)

        # 3) Pure-Python module or package in stdlib / site-packages.
        src = self._find_source(name)
        if src is not None:
            return self._mk(name, self._sys_kind(name), src, pure=True)
        pkg = self._find_package(name)
        if pkg is not None:
            init = pkg / "__init__.py"
            res = self._mk(
                name,
                self._sys_kind(name),
                init if self._is_file(init) else None,
                pure=True,
            )
            res.pkg_dir = pkg
            return res

        # 4) Built-in module compiled into the interpreter itself (no file
        #    on disk) -- already available via pythonXXX.dll, not an error.
        if name.split(".")[0] in _builtin_names():
            return ModuleNode(name=name, kind="stdlib", pure_python=True)

        # 5) Well-known stdlib runtime alias (e.g. ``os.path``).
        if name in _STDLIB_ALIASES:
            return ModuleNode(name=name, kind="stdlib", pure_python=True)

        # 6) Unresolved.  A lazy/optional import (tolerant) is skipped; a
        #    hard top-level import is an error.
        if tolerant:
            return None
        if self._in_skip_libs(name):
            self._skips.append((name, "excluded via --skip-libs",
                                importer.name if importer else ""))
            return None
        if importer is not None and self._is_package_attr(name, importer):
            return None
        self._errors.append(
            DepError(
                name=name,
                reason=self._describe_unresolved(name),
                importer=str(importer.path) if importer and importer.path else None,
            )
        )
        return None

    def _mk(
        self,
        name: str,
        kind: str,
        path: Optional[Path],
        pure: bool,
        tree: "Optional[ast.Module]" = None,
    ) -> ModuleNode:
        res = ModuleNode(
            name=name,
            kind=kind,
            path=path,
            pure_python=pure,
        )
        if pure and path is not None:
            if tree is None:
                _, tree = parse_file(path)
            res.tree = tree
        return res

    # ------------------------------------------------------------------
    # Resolution / filesystem bit.
    # ------------------------------------------------------------------
    def _find_local(self, name: str) -> "tuple[Optional[Path], Optional[ast.Module]]":
        """Locate a local project module under the project roots.

        Returns ``(path, tree)`` (both from the same ``walk_path`` pass so the
        file is parsed exactly once) or ``(None, None)`` when not found."""
        for d in self._project_dirs:
            path, tree = walk_path(d, name)
            if path is not None:
                return path, tree

        # Universal-project fixup: PEP-420-style packages whose directory
        # exists with real ``.py`` files but no ``__init__.py`` are common in
        # games/scripts glued over time (Uno's ``animation/scenes`` was one).
        # Embedded builds need a real package file to embed, so synthesize an
        # empty ``__init__.py`` (never overwriting an existing one) along the
        # whole ancestor chain of a module that demonstrably resolves here.
        for d in self._project_dirs:
            if not self._ensure_package_inits(d, name):
                continue
            path, tree = walk_path(d, name)
            if path is not None:
                return path, tree
        return None, None

    def _ensure_package_inits(self, root: Path, name: str) -> bool:
        """Create empty ``__init__.py`` for every directory prefix of *name*
        under *root* that is missing one, but only when the full module
        really lives there (a ``<root>/<name>.py`` file or a package dir with
        ``.py`` files in it).  Asset/static folders are never promoted."""
        parts = name.split(".")
        base = root.joinpath(*parts)
        if self._is_dir(base) and self._dir_looks_like_package(base):
            has_module = True
        elif self._is_file(base.with_suffix(".py")):
            has_module = True
        else:
            return False
        for i in range(1, len(parts) + 1):
            pkg_dir = root.joinpath(*parts[:i])
            if not self._is_dir(pkg_dir):
                break
            init = pkg_dir / "__init__.py"
            if not self._is_file(init):
                init.write_text("", encoding="utf-8")
                # The stat cache already answered False for this path; correct
                # it so later ``_is_file`` calls see the created file.
                self._stat_cache[init] = True
                self._created_inits.append(init)
        return True

    def _listdir(self, d: Path) -> List[str]:
        """Memoized ``os.listdir`` for one directory.

        ``_find_extension`` asks for the same sys-dir subtrees across hundreds
        of module names in a single build; caching them avoids reissuing the
        same syscalls (the pattern already used in ``libs`` for ship planning).
        Errors are not cached -- a transient ``OSError`` stays transient.
        """
        try:
            return self._listdir_cache[d]
        except KeyError:
            pass
        entries = os.listdir(d)
        self._listdir_cache[d] = entries
        return entries

    def _dir_looks_like_package(self, path: Path) -> bool:
        """True when *path* is a directory that clearly holds Python source but
        is missing ``__init__.py`` (PEP-420 style, scripts/glue in a project).

        Look for ``.py`` files one level deep so an asset/static folder with a
        stray module is not promoted to a package."""
        if not self._is_dir(path):
            return False
        for child in path.iterdir():
            if self._is_file(child) and child.suffix == ".py":
                return True
        return False

    def _is_file(self, path: Path) -> bool:
        """Memoized ``is_file``.

        The same candidate paths are stat()ed repeatedly while classifying a
        graph (a package root is probed as ``pkg/__init__.py`` by *every*
        resolution helper).  On a slow filesystem (cold AV cache, redirected
        folders) these statistics dominate the walk, so the answer per path is
        remembered for the lifetime of one build -- files do not change in the
        middle of a walk except the ``__init__.py`` files this graph itself
        creates, which update the cache explicitly."""
        try:
            return self._stat_cache[path]
        except KeyError:
            pass
        ok = path.is_file()
        self._stat_cache[path] = ok
        return ok

    def _is_dir(self, path: Path) -> bool:
        try:
            return self._stat_cache[path]
        except KeyError:
            pass
        ok = path.is_dir()
        self._stat_cache[path] = ok
        return ok

    def _ls_set(self, d: Path) -> Set[str]:
        """Set form of the memoized listing for O(1) exact-name lookup."""
        try:
            return self._listing_set[d]
        except KeyError:
            pass
        s = set(self._listdir(d))
        self._listing_set[d] = s
        return s

    def _stems(self, d: Path) -> "Dict[str, List[str]]":
        """Per-directory index: module-name stem -> matching listing entries.

        ``_find_extension`` matches tagged extension names such as
        ``color.cp312-win_amd64.pyd`` by the stem that precedes the first dot.
        Building this index once per directory turns the per-query full-listing
        scan (hundreds of entries times hundreds of module names) into a
        constant-time lookup against the handful of entries that share the
        queried stem."""
        try:
            return self._dir_stems[d]
        except KeyError:
            pass
        idx: "Dict[str, List[str]]" = {}
        for e in self._listdir(d):
            idx.setdefault(e.split(".", 1)[0], []).append(e)
        self._dir_stems[d] = idx
        return idx

    def _find_extension(self, name: str) -> Optional[Path]:
        # Match against *actual* directory listings (== on-disk case), never
        # via ``Path.glob`` / ``is_file`` which are case-insensitive on
        # Windows: ``pygame.Color`` (a class attribute) would otherwise
        # resolve to the ``color.cp312-win_amd64.pyd`` sibling of the real
        # ``pygame.color`` module, shipping a duplicate extension under the
        # wrong name.
        parts = name.split(".")
        leaf = parts[-1]
        rel_dir = "/".join(parts[:-1])
        for base in self._sys_dirs or []:
            d = base / rel_dir if rel_dir else base
            try:
                self._listdir(d)
            except OSError:
                continue
            entry_set = self._ls_set(d)
            stem_idx = self._stems(d)
            for suf in self._platform_ext():
                if (leaf + suf) in entry_set:
                    return d / (leaf + suf)
                for e in stem_idx.get(leaf, ()):
                    if e.endswith(suf):
                        return d / e
                # extension package root, e.g. numpy/__init__.pyd (or
                # numpy/__init__.cp312-win_amd64.pyd).
                pkg = base / (name.replace(".", "/"))
                if self._is_dir(pkg):
                    try:
                        self._listdir(pkg)
                    except OSError:
                        continue
                    pkg_set = self._ls_set(pkg)
                    pkg_stem_idx = self._stems(pkg)
                    for psuf in self._platform_ext():
                        if ("__init__" + psuf) in pkg_set:
                            return pkg / ("__init__" + psuf)
                        for e in pkg_stem_idx.get("__init__", ()):
                            if e.endswith(psuf):
                                return pkg / e
        return None

    def _find_source(self, name: str) -> Optional[Path]:
        for base in self._sys_dirs or []:
            p = base / (name.replace(".", "/") + ".py")
            # Windows ignores case here, ``import`` does not.
            if self._is_file(p) and p.name in self._ls_set(p.parent):
                return p
        return None

    def _find_package(self, name: str) -> Optional[Path]:
        for base in self._sys_dirs or []:
            pkg = base / name.replace(".", "/")
            if self._is_file(pkg / "__init__.py") and pkg.name in self._ls_set(pkg.parent):
                return pkg
        return None

    def _platform_ext(self) -> "tuple[str, ...]":
        return _EXT_SUFFIXES if sys.platform == "win32" else (".so", ".dylib")

    def _sys_kind(self, name: str) -> str:
        # Conservative: everything under the resolved sys dirs we treat as
        # "stdlib" unless proven third-party.  We keep it simple and exact --
        # both are shipped the same way in embed mode, so the label is
        # informational only.
        return "stdlib"

    def _describe_unresolved(self, name: str) -> str:
        return f"module not found on disk: {name}"

    def _default_sys_dirs(self) -> List[Path]:
        dirs: List[Path] = []
        # Search both the active prefix and the base prefix (a venv's stdlib
        # lives under base_prefix on Windows/Linux).
        prefixes = []
        for attr in ("base_prefix", "prefix"):
            p = Path(getattr(sys, attr, "") or ".")
            if p not in prefixes:
                prefixes.append(p)
        for prefix in prefixes:
            if sys.platform == "win32":
                lib = prefix / "Lib"
                if lib.is_dir():
                    dirs.append(lib)
                sp = prefix / "Lib" / "site-packages"
                if sp.is_dir():
                    dirs.append(sp)
                dlls = prefix / "DLLs"
                if dlls.is_dir():
                    dirs.append(dlls)
            else:
                lib = prefix / "lib"
                if lib.is_dir():
                    dirs.append(lib)
                # site-packages inside lib/<pyver>/site-packages
                sp = prefix / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
                if sp.is_dir():
                    dirs.append(sp)
        # Third-party packages can live only in a host interpreter's
        # site-packages (the embedded tool ships stdlib but no site-packages):
        # resolve them there when such an interpreter is available.
        for host in _host_site_packages():
            if host not in dirs:
                dirs.append(host)
        try:
            import sysconfig

            for key in ("purelib", "platlib"):
                p = Path(sysconfig.get_paths().get(key, ""))
                if p.is_dir() and p not in dirs:
                    dirs.append(p)
        except Exception:
            pass
        # Fallback: the interpreter itself may be running from a prefix it
        # cannot derive (an embedded/python-standalone launcher whose getpath
        # cannot locate the DLL's home).  ``sys.path`` still carries the real
        # library dir resolved at startup, so pick any entry that demonstrably
        # holds the standard library (``os.py`` is always part of it).  The
        # ``os.py`` marker keeps unrelated entries (``_libs``, project roots)
        # out.
        for entry in sys.path:
            d = Path(entry)
            if d not in dirs and (d / "os.py").is_file():
                dirs.append(d)
                if sys.platform == "win32":
                    dlls = d / "DLLs"
                    if dlls.is_dir():
                        dirs.append(dlls)
        # PYTHONPATH behaves exactly like at a plain interpreter: directories
        # added there (e.g. an app's own ``site-packages``) become searchable
        # for auto-collected libraries.  This is what lets an embedded exe
        # build projects whose dependencies live outside its own _libs.
        for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep):
            d = Path(entry)
            if d and d.is_dir() and d not in dirs:
                dirs.append(d)
        return [d for d in dirs if d.is_dir()]
