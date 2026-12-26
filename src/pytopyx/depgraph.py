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
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from pytopyx.imports import find_module_file, parse_file, walk_path
from pytopyx.importscan import Imports, scan
from pytopyx.modulefiles import ModuleFiles
from pytopyx.packages import Package, PackageIndex, project_requirements
from pytopyx.proc import NO_WINDOW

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

# Tools for development and for building packages.  A library that can do without
# them is shipped without them.
_DEV_TOOLS = (
    "IPython", "ipykernel", "pytest", "_pytest",
    "setuptools", "pkg_resources", "_distutils_hack",
    "cffi.setuptools_ext", "cffi.recompiler", "cffi.verifier",
    "cffi._shimmed_dist_utils",
    "pydoc", "pydoc_data", "doctest", "unittest", "pdb",
)

# Packages a library offers as an extra are added if they are this small and
# the program imports the library itself.
_SMALL_EXTRA = 5_000_000

# stdlib dotted names that are runtime aliases to real modules and therefore
# have no ``<pkg>/<sub>.py`` file on disk: ``os.path`` is ``ntpath`` /
# ``posixpath`` injected by ``os``, ``collections.abc`` lost its file in 3.14.
# The frozen parts of importlib are inside the interpreter.
# These are always available and never an auto-collection error.
_STDLIB_ALIASES = {
    "os.path", "collections.abc",
    "_frozen_importlib", "_frozen_importlib_external",
}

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
    # Extension modules only work with the Python they were built for, so its
    # packages come first.
    own = f"python{sys.version_info.major}{sys.version_info.minor}"
    return sorted(found, key=lambda sp: sp.parents[1].name.lower() != own)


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


def _is_under(name: str, prefixes: "Sequence[str]") -> bool:
    return any(name == p or name.startswith(p + ".") for p in prefixes)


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
    # The program loads this module whenever it runs, or imports it itself.
    needed: bool = False
    # Installed package the module belongs to.
    package: Optional[Package] = None


@dataclass
class DepError:
    """An import that could not be auto-resolved."""

    name: str
    reason: str
    importer: Optional[str] = None
    # What to install instead of guessing the package from the module's name.
    requirement: Optional[str] = None


@dataclass
class Graph:
    """Result of a dependency walk."""

    nodes: "Dict[str, ModuleNode]" = field(default_factory=dict)
    errors: "List[DepError]" = field(default_factory=list)
    skips: "List[tuple[str, str, Optional[str]]]" = field(default_factory=list)
    # ``__init__.py`` files auto-synthesized by the universal-package fixup.
    created_inits: "List[Path]" = field(default_factory=list)
    # Installed packages whose name and version the program can ask for.
    packages: "List[Package]" = field(default_factory=list)
    # Package left out -> packages that support it.
    left_out: "Dict[str, List[str]]" = field(default_factory=dict)
    # ``file:line`` of project imports whose module name is not known.
    unknown_imports: "List[str]" = field(default_factory=list)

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
            "left_out": self.left_out,
            "unknown_imports": self.unknown_imports,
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
        self._files = ModuleFiles()
        self._listed: Dict[str, Path] = {}
        self._scans: Dict[str, Imports] = {}
        # Packages the project works with, by normalized name.
        self._known: Set[str] = set()
        # (importer, module) -> its package, for optional imports not followed.
        self._left_out: Dict[Tuple[str, str], Package] = {}
        self._local_work: List[str] = []
        self._library_work: List[str] = []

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
        add_libs: "Sequence[str]" = (),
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

        ``add_libs`` names modules or packages to add although no import leads
        to them.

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
        self._files.dirs = self._sys_dirs
        self._packages = PackageIndex(self._sys_dirs)
        self._on_progress = on_progress

        # Seed with the entry modules (always local).
        for i, ep in enumerate(entry_paths):
            self._adopt_local(ep, entry=i == 0)

        self._local_work = [n.name for n in self._nodes.values() if n.tree is not None]
        self._walk_project()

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
                tolerant=True, extra=True, needed=True)
            self._local_work.append(name)
            self._walk_project()

        # A parent package is only ever created as a side effect of adopting
        # one of its children, so its own imports may not be scanned yet.
        while self._local_work.extend(self._adopt_local_parents()) or self._local_work:
            self._walk_project()

        self._find_known_packages()
        for wanted in add_libs:
            self._include(wanted)
        self._walk_libraries()

        # What was left out as optional may be there for another reason.  Then
        # the optional code works too and needs its modules.
        while True:
            shipped = {n.package.name for n in self._nodes.values() if n.package}
            again = {importer for (importer, _), package in self._left_out.items()
                     if package.name in shipped - self._known}
            self._known |= shipped
            if not again:
                break
            self._library_work.extend(sorted(again))
            self._walk_libraries()

        return self._result()

    def _result(self) -> Graph:
        packages = {n.package.name: n.package for n in self._nodes.values() if n.package}
        left_out: "Dict[str, Set[str]]" = {}
        for (importer, _), package in self._left_out.items():
            source = self._nodes[importer].package
            if source is not None and package.name not in packages:
                left_out.setdefault(package.name, set()).add(source.name)
        for found in self._scans.values():
            for name in found.metadata:
                package = self._packages.find(name)
                if package is not None:
                    packages[package.name] = package
        skips = {
            (name, reason, importer): None for name, reason, importer in self._skips
            if name not in self._nodes
        }
        return Graph(
            nodes=self._nodes,
            errors=list(self._errors),
            skips=list(skips),
            created_inits=list(self._created_inits),
            packages=[packages[name] for name in sorted(packages)],
            left_out={name: sorted(left_out[name]) for name in sorted(left_out)},
            unknown_imports=[
                f"{self._nodes[name].path.name}:{line}"
                for name, found in self._scans.items()
                if self._nodes[name].kind == "local"
                for line, package in found.unknown if not self._project_modules(package)
            ],
        )

    def _walk_project(self) -> None:
        while self._local_work:
            self._follow_imports(self._local_work.pop())

    def _walk_libraries(self) -> None:
        while self._library_work or self._local_work:
            # A library can import a module of the project.
            self._walk_project()
            if self._library_work:
                self._follow_imports(self._library_work.pop())

    def _scan(self, node: ModuleNode) -> Imports:
        found = self._scans.get(node.name)
        if found is None:
            local = node.kind == "local"
            tree = node.tree
            if tree is None and node.path is not None and not node.pure_python:
                tree = self._source_of_extension(node.path)
            found = (scan(tree, node.path, node.tolerant, is_main=local, project=local)
                     if tree is not None else Imports())
            if tree is None and node.package and "__mypyc" not in node.name:
                # The imports of a binary are not visible, but it was built for
                # the packages its own package requires.
                found.tolerant = self._packages.required_modules(node.package)
                found.hard = set(found.tolerant)
            self._scans[node.name] = found
            if self._on_progress is not None and len(self._scans) % 25 == 0:
                self._on_progress(len(self._scans), len(self._nodes))
        return found

    @staticmethod
    def _source_of_extension(path: Path) -> "Optional[ast.Module]":
        """``md.py`` next to ``md.cp312-win_amd64.pyd`` compiled from it."""
        source = path.with_name(path.name.split(".")[0] + ".py")
        return parse_file(source)[1] if source.is_file() else None

    def _follow_imports(self, name: str) -> None:
        node = self._nodes[name]
        found = self._scan(node)
        node.strict_imports, node.tolerant_imports = found.strict, found.tolerant
        # Sorted: the first import that reaches a module decides how it is
        # treated, so a set's random order gave random results.
        for child in sorted(found.strict | found.tolerant):
            optional = node.tolerant or child in found.tolerant
            needed = node.kind == "local" or (node.needed and child in found.hard)
            self._follow(child, node, optional, needed)
        if node.package is not None:
            for sibling in self._loaded_with(node.package):
                self._follow(sibling, node, True, node.needed)
            for _, package in found.unknown:
                # Libraries that compute module names mean their own modules:
                # codecs, dialects, backends.
                folder = node.path.parent
                if package:
                    folder = node.package.site.joinpath(*package.split("."))
                if folder != node.package.site:
                    for sibling in node.package.modules_below(folder):
                        self._follow(sibling, node, True, False)
        elif node.kind == "local":
            for _, package in found.unknown:
                for sibling in self._project_modules(package):
                    self._follow(sibling, node, True, True)

    def _project_modules(self, package: str) -> "List[str]":
        """The modules in the folder of a project package."""
        for root in self._project_dirs if package else ():
            folder = root.joinpath(*package.split("."))
            if folder.is_dir():
                return sorted(
                    f"{package}.{f.stem}" for f in folder.glob("*.py")
                    if f.stem.isidentifier() and f.stem != "__init__")
        return []

    def _loaded_with(self, package: Package) -> "List[str]":
        """Modules of *package* that are loaded without an import statement."""
        return package.root_extensions + package.own_plugins

    def _follow(self, name: str, importer: ModuleNode, optional: bool,
                needed: bool) -> None:
        """*importer* imports *name*: add the module or note why not."""
        node = self._nodes.get(name)
        if node is None:
            node = self._classify(name, importer, tolerant=optional)
            if node is None:
                # A library that cannot load without it would only fail when the
                # finished program runs.  Of mypyc's helper modules the sources
                # are used instead.
                if (optional and needed and importer.kind != "local"
                        and name in self._files.other_python
                        and "__mypyc" not in name
                        and all(e.name != name for e in self._errors)):
                    self._report_unresolved(name, importer)
                return
            if node.kind != "local":
                node.package = self._packages.owner(node.path)
            reason = self._skip_reason(name, node, importer, needed)
            if reason is not None:
                self._skips.append((name, reason, importer.name))
                return
            node.tolerant = optional
            node.needed = needed
            self._nodes[name] = node
            if node.kind == "local":
                node.needed = True
                self._local_work.append(name)
                self._local_work.extend(self._adopt_local_parents(name))
            else:
                self._library_work.append(name)
                if "." in name:
                    # Importing a.b runs a/__init__ first.
                    self._follow(name.rpartition(".")[0], importer, True, needed)
            return
        if node.kind == "local":
            if node.tolerant and not optional:
                # First reached lazily: its imports are not optional after all.
                node.tolerant = False
                self._scans.pop(name, None)
                self._local_work.append(name)
        elif needed and not node.needed:
            node.needed = True
            self._library_work.append(name)
            if "." in name:
                self._follow(name.rpartition(".")[0], importer, True, True)

    def _find_known_packages(self) -> None:
        """Packages the project imports, lists as requirements or names in a
        string (``engine="openpyxl"``), with all that they require."""
        known: "Set[str]" = set()
        self._direct: "Set[str]" = set()
        for node in self._nodes.values():
            if node.package is not None:
                self._direct.add(node.package.name)
        for name, found in self._scans.items():
            if self._nodes[name].kind == "local":
                for text in found.strings:
                    package = text.isidentifier() and self._packages.providing(text)
                    if package:
                        known.add(package.name)
        known |= self._direct | project_requirements(self._project_dirs)
        for name in list(known):
            package = self._packages.find(name)
            if package is not None:
                known |= self._packages.needs(package)
        self._known = known

    def _include(self, wanted: str) -> None:
        package = self._packages.find(wanted)
        names = [wanted]
        if package is not None:
            self._known |= {package.name} | self._packages.needs(package)
            names = sorted(package.top_modules)
        root = next(iter(self._nodes.values()))
        found = False
        for name in names:
            self._follow(name, root, True, True)
            found = found or name in self._nodes
        if not found:
            self._errors.append(DepError(
                wanted, "requested with --include, but not installed"))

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
        needed: bool = False,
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
        by_project = importer.kind == "local"
        if needed and not by_project:
            return None
        if self._skip_test_trees and node.path is not None and _under_test_tree(
            node.path
        ):
            return "test/tests tree"
        if by_project:
            return None
        package, source = node.package, importer.package
        tool = _is_under(name, _DEV_TOOLS) and not _is_under(importer.name, _DEV_TOOLS)
        # pygame and pygame-ce install into one folder.
        if (package is None or package is source
                or name.split(".")[0] == importer.name.split(".")[0]):
            return "development tool, optional for the library" if tool else None
        if source is None:
            if not self._in_library(importer) and not tool:
                return None  # it does not say what it requires
        elif package.name in self._packages.needs(source):
            return None
        elif source.name in self._direct and self._is_small_extra(source, package):
            return None
        if package.name in self._known and (not tool or package.name in self._direct):
            return None
        self._left_out[importer.name, name] = package
        return f"optional for {source.name if source else importer.name}"

    def _in_library(self, node: ModuleNode) -> bool:
        """Is *node* part of the standard library?"""
        if node.path is None:
            return True
        for folder in self._sys_dirs or ():
            if self._files.is_file(folder / "os.py") and folder in node.path.parents:
                return "site-packages" not in node.path.relative_to(folder).parts
        return node.path.parent.name == "DLLs"

    def _is_small_extra(self, source: Package, package: Package) -> bool:
        if package.name not in source.offered_extras:
            return False
        names = {package.name} | self._packages.needs(package)
        found = [p for p in map(self._packages.find, names - self._known) if p]
        return sum(p.size for p in found) <= _SMALL_EXTRA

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
            needed=True,
        )
        _, res.tree = parse_file(path)
        self._nodes[name] = res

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
                self._nodes[prefix].needed = True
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
        ext = self._files.extension(name)
        if ext is not None:
            return self._mk(name, "stdlib", ext, pure=False)

        # 3) Pure-Python module or package in stdlib / site-packages.
        src = self._files.source(name)
        if src is not None:
            return self._mk(name, "stdlib", src, pure=True)
        pkg = self._files.package(name)
        if pkg is not None:
            init = pkg / "__init__.py"
            res = self._mk(
                name,
                "stdlib",
                init if self._files.is_file(init) else None,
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
        self._report_unresolved(name, importer)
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
        if self._files.is_dir(base) and self._dir_looks_like_package(base):
            has_module = True
        elif self._files.is_file(base.with_suffix(".py")):
            has_module = True
        else:
            return False
        for i in range(1, len(parts) + 1):
            pkg_dir = root.joinpath(*parts[:i])
            if not self._files.is_dir(pkg_dir):
                break
            init = pkg_dir / "__init__.py"
            if not self._files.is_file(init):
                init.write_text("", encoding="utf-8")
                # The stat cache already answered False for this path; correct
                # it so later ``_is_file`` calls see the created file.
                self._files.created(init)
                self._created_inits.append(init)
        return True

    def _dir_looks_like_package(self, path: Path) -> bool:
        """True when *path* is a directory that clearly holds Python source but
        is missing ``__init__.py`` (PEP-420 style, scripts/glue in a project).

        Look for ``.py`` files one level deep so an asset/static folder with a
        stray module is not promoted to a package."""
        if not self._files.is_dir(path):
            return False
        for child in path.iterdir():
            if self._files.is_file(child) and child.suffix == ".py":
                return True
        return False

    def _report_unresolved(self, name: str, importer: "Optional[ModuleNode]") -> None:
        reason, requirement = f"module not found on disk: {name}", None
        other = self._files.other_python.get(name)
        if other is not None:
            reason = (f"{other} is for another Python, not for "
                      f"{sys.version_info[0]}.{sys.version_info[1]}")
            package = self._packages.owner(other)
            if package is not None:
                requirement = f"{package.name}=={package.version}"
        self._errors.append(DepError(
            name, reason, str(importer.path) if importer and importer.path else None,
            requirement))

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
            if entry and d.is_dir() and d not in dirs:
                dirs.append(d)
        return [d for d in dirs if d.is_dir()]
