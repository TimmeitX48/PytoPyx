"""Import resolution for PyToPyX.

``ModuleResolver`` answers two questions the type inference needs to ask about
a module's imports:

  1. Is a given top-level alias actually ``numpy`` (so that ``np.zeros`` and
     ``from numpy import zeros`` are recognized as array constructors, instead
     of relying on stringly-typed name matching)?
  2. Does a local ``.py`` module define a function whose return type we can
     reuse in the current module?

Design rules:

  * ``numpy`` (and ``numpy.<submodule>``) and well-known standard imports are
    recognized by qualified name -- we do not try to open them on disk.
  * Local modules are located relative to the source file and parsed (AST only)
    so their function signatures can be reused.  Recursion into transitively
    imported local modules is supported with a visited-set to break cycles.
  * Anything that cannot be resolved (third-party, C extensions, not present on
    disk) is reported as ``kind="unknown"``.  The inferencer then simply does
    not derive types from it and the code is left untouched (it stays a valid
    ``.pyx``).
"""

from __future__ import annotations

import ast
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

# numpy array-construction functions we know how to type.
NUMPY_ARRAY_FUNCS = {"zeros", "ones", "empty", "full", "array", "arange", "linspace"}

# Standard-library modules that need no disk resolution.
_STDLIB = {
    "math",
    "os",
    "sys",
    "io",
    "json",
    "re",
    "itertools",
    "functools",
    "collections",
    "random",
    "time",
    "datetime",
    "pathlib",
    "typing",
}

_NUMPY_TOP = ("numpy",)

# ----------------------------------------------------------------------
# Shared filesystem helpers.
#
# These are used both by :class:`ModuleResolver` (type inference) and by
# :class:`pytopyx.depgraph.DependencyGraph` (auto-collection for embed
# builds).  They only read source files from disk and parse them with
# ``ast`` -- they never execute module code.
# ----------------------------------------------------------------------


def parse_file(path: "str | Path") -> "tuple[Path | None, ast.Module | None]":
    """Parse a source file into an AST without executing it.

    Returns ``(path, tree)`` or ``(None, None)`` when the file cannot be
    read or parsed.
    """
    path = Path(path)
    try:
        return path, ast.parse(path.read_bytes(), filename=str(path))
    except (OSError, SyntaxError):
        return None, None


def _exact_case(path: Path) -> bool:
    """Is *path* spelled as on disk?

    Windows finds ``mole.py`` for ``Mole.py`` too, but Python's import system
    does not: in ``from widgets import Mole`` the name is a class.
    """
    try:
        return path.name in os.listdir(path.parent)
    except OSError:
        return False


def walk_path(
    start: "str | Path", realname: str
) -> "tuple[Path | None, ast.Module | None]":
    """Resolve a dotted module name to a ``.py`` file under *start*.

    * ``pkg.mod``     -> ``<start>/pkg/mod.py`` (or ``pkg/__init__.py`` when
      ``mod`` is itself a package).
    * ``pkg``         -> ``<start>/pkg/__init__.py``.

    Returns ``(path, tree)`` or ``(None, None)`` when not found.
    """
    start = Path(start)
    parts = realname.split(".")
    cur = start
    for i, part in enumerate(parts):
        is_last = i == len(parts) - 1
        pkg_dir = cur / part
        pkg_init = pkg_dir / "__init__.py"
        if pkg_init.is_file() and _exact_case(pkg_dir):
            if is_last:
                return parse_file(pkg_init)
            cur = pkg_dir
            continue
        if is_last:
            modpy = cur / f"{part}.py"
            if modpy.is_file() and _exact_case(modpy):
                return parse_file(modpy)
        return None, None
    return None, None


def find_module_file(
    realname: str, search_dirs: "list[str | Path]"
) -> "tuple[Path | None, ast.Module | None]":
    """Search *search_dirs* (in order) for the dotted module *realname*.

    Returns the first hit as ``(path, tree)``, else ``(None, None)``.
    """
    for d in search_dirs:
        result = walk_path(d, realname)
        if result[0] is not None:
            return result
    return None, None


def resolve_relative(module: str, level: int, source_path: "str | Path") -> str:
    """Resolve a relative import to an absolute dotted name.

    ``source_path`` is the importing file.  ``from . import x`` (level=1)
    resolves to the package that contains the source file, ``from .. import
    x`` walks one level up, and so on.

    The package name is built from every enclosing directory that looks like
    a regular package (has an ``__init__.py``), so a nested package such as
    ``numpy/_utils/__init__.py`` resolves ``from ._conversions import ...``
    to ``numpy._utils._conversions`` (not just ``_utils._conversions``).
    """
    cur = Path(source_path).parent
    for _ in range(level - 1):
        cur = cur.parent

    parts: "list[str]" = []
    node = cur
    while (node / "__init__.py").is_file() or (node / "__init__.pyi").is_file():
        parts.append(node.name)
        parent = node.parent
        if parent == node:
            break
        node = parent
    parts.reverse()
    pkg = ".".join(parts)

    if module:
        return f"{pkg}.{module}" if pkg else module
    return pkg


@dataclass
class ResolvedModule:
    """The outcome of resolving a single ``import`` statement alias."""

    alias: str
    realname: str
    # One of: "numpy", "local", "stdlib", "unknown".
    kind: str = "unknown"
    # Absolute path to the resolved local module, if any.
    path: Optional[Path] = None
    # Parsed AST (local modules only).
    tree: Optional[ast.Module] = None
    # For "local_attr" aliases (from local import func): the base module name.
    parent_realname: Optional[str] = None


class ModuleResolver:
    """Locate and classify the imports of one source module."""

    def __init__(self, source_path: "str | Path") -> None:
        self.source_path = Path(source_path)
        # The directory to search for local modules.
        self.base_dir = self.source_path.parent
        # alias -> ResolvedModule
        self.modules: Dict[str, ResolvedModule] = {}
        # numpy top-level names bound directly, e.g. "from numpy import zeros"
        # maps "zeros" -> "zeros" (the numpy function name).
        self.numpy_direct: Dict[str, str] = {}
        # local module realname -> {funcname: (return_ctype, {arg: ctype})}
        self._local_signatures: Dict[str, Dict[str, Tuple[Optional[str], Dict]]] = {}
        # local module realname currently being inferred (cross-module cycle guard)
        self._signature_in_progress: Set[str] = set()
        #: ``callable(tree, path) -> signatures`` overriding the default
        #: heuristic inference; set by the Cython translator.
        self.signature_source = None

    # ------------------------------------------------------------------
    # Public entry
    # ------------------------------------------------------------------
    def collect(self, tree: ast.Module) -> "ModuleResolver":
        """Scan a module's top-level imports and populate the resolver."""
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    self._register_module(alias.name, alias.asname)
            elif isinstance(stmt, ast.ImportFrom):
                self._register_from(
                    stmt.module or "", stmt.names, level=stmt.level
                )
        return self

    # ------------------------------------------------------------------
    # Lookup helpers for the inferencer
    # ------------------------------------------------------------------
    def is_numpy_module(self, alias: str) -> bool:
        mod = self.modules.get(alias)
        return mod is not None and mod.kind == "numpy"

    def numpy_direct_name(self, name: str) -> Optional[str]:
        """Map a bare Name to the numpy function if imported via from-import.

        e.g. ``from numpy import zeros`` -> ``zeros`` (returns "zeros").
        """
        return self.numpy_direct.get(name)

    # ------------------------------------------------------------------
    # Local module signatures (cross-module return inference)
    # ------------------------------------------------------------------
    def local_function_signature(
        self, alias: str, funcname: str
    ) -> Tuple[Optional[str], Dict[str, str]]:
        """Return (return_ctype, arg_types) for a function in a local module.

        Performs a minimal single-module inference over the imported local
        module, cached per module.  Returns (None, {}) when unknown.
        """
        mod = self.modules.get(alias)
        if mod is None:
            return None, {}
        if mod.kind == "local":
            return self._signatures_for(mod).get(funcname, (None, {}))
        if mod.kind == "local_attr":
            # from helpers import compute -> the real function name is the
            # attribute part of the realname; ensure the base module is parsed.
            base = getattr(mod, "parent_realname", None) or mod.realname.split(".")[0]
            base_mod = self._ensure_local(base)
            return self._signatures_for(base_mod).get(funcname, (None, {}))
        return None, {}

    def local_function_return(self, alias: str, funcname: str) -> Optional[str]:
        return self.local_function_signature(alias, funcname)[0]

    def local_signatures(
        self, alias: str
    ) -> "Dict[str, Tuple[Optional[str], Dict]]":
        """All function signatures of a local module (alias or attr alias).

        Returns {funcname: (return_ctype, {arg: ctype})}.  Empty when the
        module cannot be resolved.
        """
        mod = self.modules.get(alias)
        if mod is None:
            return {}
        if mod.kind == "local":
            return dict(self._signatures_for(mod))
        if mod.kind == "local_attr":
            base = getattr(mod, "parent_realname", None) or mod.realname
            base_mod = self._ensure_local(base)
            return dict(self._signatures_for(base_mod))
        return {}

    def is_cimportable(self, alias: str) -> bool:
        """Can ``import <alias>`` be rewritten to ``cimport <alias>``?

        True when the local module exposes at least one fully-typed function --
        i.e. a cimportable C interface can be generated for it.  Anything
        unresolved or untyped is not rewritable (stay a safe Python import).
        """
        mod = self.modules.get(alias)
        if mod is None or mod.kind not in ("local", "local_attr"):
            return False
        for ret, args in self.local_signatures(alias).values():
            if ret is not None and args and all(args.values()):
                return True
        return False

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------
    def _register_module(self, realname: str, asname: Optional[str]) -> None:
        alias = asname or realname
        kind = self._classify(realname)
        mod = ResolvedModule(alias=alias, realname=realname, kind=kind)
        if kind == "local":
            path, tree = self._find_local(realname)
            mod.path = path
            mod.tree = tree
        self.modules[alias] = mod

    def _register_from(
        self, module: str, names: list, level: int = 0
    ) -> None:
        # Resolve relative imports to absolute names.
        if level > 0:
            realname = self._resolve_relative(module, level)
        else:
            realname = module

        kind = self._classify(realname)
        for n in names:
            if n.name == "*":
                continue
            alias = n.asname or n.name
            if kind == "numpy" and n.name in NUMPY_ARRAY_FUNCS:
                self.numpy_direct[alias] = n.name
                self.modules[alias] = ResolvedModule(alias, realname, "numpy")
            elif kind == "numpy":
                # from numpy import submodule -- register the submodule
                # itself as numpy so ``nfft.fft(...)`` is recognized.
                self.modules[alias] = ResolvedModule(
                    alias, f"numpy.{n.name}", "numpy"
                )
            elif kind == "local":
                # from pkg.sub import f -> register parent module and the attr
                # from . import x -> register parent package and the attr
                if module:
                    parent = realname
                else:
                    parent = self._resolve_relative("", level)
                self.modules[alias] = ResolvedModule(
                    alias, realname, "local_attr"
                )
                self.modules[alias].parent_realname = parent
                # Ensure the parent module itself is registered
                if parent not in self.modules:
                    self._ensure_local(parent)
            else:
                self.modules[alias] = ResolvedModule(alias, realname, kind)

    def _ensure_local(self, base: str) -> ResolvedModule:
        """Return (creating if needed) a local ResolvedModule for *base*."""
        existing = self.modules.get(base)
        if existing is not None and existing.kind == "local":
            return existing
        mod = ResolvedModule(alias=base, realname=base, kind="local")
        mod.path, mod.tree = self._find_local(base)
        self.modules[base] = mod
        return mod

    def _resolve_relative(self, module: str, level: int) -> str:
        """Resolve a relative import to an absolute dotted name (see the
        module-level :func:`resolve_relative`)."""
        return resolve_relative(module, level, self.source_path)

    def _classify(self, realname: str) -> str:
        top = realname.split(".")[0]
        if top in _NUMPY_TOP:
            return "numpy"
        if top in _STDLIB:
            return "stdlib"
        base = realname.split(".")[0]
        if self._find_local(base)[0] is not None:
            return "local"
        return "unknown"

    def _find_local(self, realname: str) -> Tuple[Optional[Path], Optional[ast.Module]]:
        """Locate a local module relative to the source file.

        Handles both single-module (``helpers``) and dotted-package paths
        (``helpers.advanced``, ``pkg.sub.deep``).  Searches from
        ``base_dir`` first, then from ``base_dir.parent`` to support files
        inside a package resolving to the package itself.
        """
        return find_module_file(realname, (self.base_dir, self.base_dir.parent))

    # ------------------------------------------------------------------
    # Local signature inference (cached)
    # ------------------------------------------------------------------
    def _signatures_for(
        self,
        mod: ResolvedModule,
        _visited: Optional[Set[str]] = None,
    ) -> Dict[str, Tuple[Optional[str], Dict[str, str]]]:
        """Infer signatures for a local module (cached).

        Recursion into transitively-imported local modules is supported.
        Cycle protection uses a resolver-wide in-progress set so mutual
        recursion across two or more modules cannot re-enter inference.
        """
        if mod.realname in self._local_signatures:
            return self._local_signatures[mod.realname]
        in_progress = self._signature_in_progress
        if mod.realname in in_progress:
            return {}
        sig: Dict[str, Tuple[Optional[str], Dict[str, str]]] = {}
        if mod.tree is not None and self.signature_source is not None:
            sig = self.signature_source(mod.tree, mod.path)
        elif mod.tree is not None:
            in_progress.add(mod.realname)
            try:
                from .inferencer import TypeInferencer

                ti = TypeInferencer()
                ti.bind_resolver(self).infer(mod.tree)
                for fn_name, info in ti.functions.get("<module>", {}).items():
                    sig[fn_name] = (info.return_type, dict(info.arg_types))
            finally:
                in_progress.discard(mod.realname)
        self._local_signatures[mod.realname] = sig
        return sig
