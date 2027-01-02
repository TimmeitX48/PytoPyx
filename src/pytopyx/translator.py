"""Orchestrator that wires inference and generation together.

``Translator`` is the single public entry point used both by the CLI and by
library consumers.  It performs, in order:

  1. parse the input ``.py`` source into an AST (``ast.parse``);
  2. run :class:`ProvenTypes` over that AST to build the type map;
  3. run :class:`PyxGenerator` over the same AST to emit the annotations;
  4. write the resulting ``.pyx`` file;
  5. return a machine-readable report of every applied annotation.

The design keeps the two passes deliberately decoupled so that a future
Rust/PyO3 backend can reuse the same inference result without touching the
Python generator (see :mod:`pytopyx.backends` — ``RustPyO3Backend``).  The
``backend`` constructor argument selects the emitter and currently defaults
to the Cython generator.
"""

from __future__ import annotations

import ast
import logging
import re
from pathlib import Path
from typing import Dict, List, Optional

from .backends import Backend, make_backend
from .config import Config
from .cythonsafe import free_sizeof
from .generator import PyxGenerator
from .inferencer import TypeInferencer
from .matching import lower_match
from .models import Annotation
from .optimize import eliminate_dead_stores, fold_constants, iterative_loops
from .prover import ProvenTypes
from .speed import read_lines


class _DirnameFileRewriter(ast.NodeTransformer):
    """Replace ``os.path.dirname(__file__)`` with a virtual-root constant.

    Embedded (Cython inittab) modules have no real ``__file__``, so user code
    that builds asset paths from it crashes before the pygame shim can resolve
    anything.  Rewriting the expression into the module's virtual asset dir
    constant keeps ``os.path.join(dirname, 'assets') + '/logo.png'`` working
    verbatim; ``_pytopyx_assets.resolve`` later maps those paths to pak
    entries.
    """

    def __init__(self, value: str) -> None:
        super().__init__()
        self.value = value

    def _is_dirname_file(self, node: "ast.AST") -> bool:
        return bool(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "dirname"
            and isinstance(node.func.value, ast.Attribute)
            and node.func.value.attr == "path"
            and isinstance(node.func.value.value, ast.Name)
            and node.func.value.value.id == "os"
            and len(node.args) == 1
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "__file__"
        )

    def visit_Call(self, node: "ast.Call") -> "ast.AST":
        self.generic_visit(node)
        if self._is_dirname_file(node):
            return ast.copy_location(ast.Constant(value=self.value), node)
        return node


def rewrite_dirname_file(tree: "ast.Module", value: str) -> "ast.Module":
    """Rewrite every ``os.path.dirname(__file__)`` call in *tree* to the
    virtual-asset-dir constant *value* (see :class:`_DirnameFileRewriter`)."""
    return _DirnameFileRewriter(value).visit(tree)


class Translator:
    """Compile an ordinary ``.py`` module into an annotated ``.pyx`` file.

    ``backend`` selects the output emitter.  The default is the Cython
    generator; a future Rust/PyO3 backend (see :mod:`pytopyx.backends`) can be
    supplied by name without changing the analysis pipeline.

    ``logger`` receives detailed, developer-oriented information (write it to a
    file).  ``enable_cdef_class`` toggles the automatic ``cdef class``
    promotion.

    ``trust_annotations`` treats ``float`` annotations as a promise about the
    values (see :mod:`pytopyx.prover`); with ``False`` the output behaves
    exactly like the source.  ``cross_module`` allows static ``cimport`` of
    sibling modules, which requires those to be compiled too.
    """

    def __init__(
        self,
        backend: "str | Backend" = "cython",
        *,
        logger: "Optional[logging.Logger]" = None,
        enable_cdef_class: bool = True,
        absolutize_relative: bool = False,
        dirname_file_value: "Optional[str]" = None,
        uncondition_main_guard: bool = False,
        trust_annotations: bool = True,
        cross_module: bool = True,
        report_speed: bool = False,
    ) -> None:
        self.trust_annotations = trust_annotations
        self.cross_module = cross_module
        self.report_speed = report_speed
        #: see :func:`pytopyx.speed.speed_report`.
        self.speed: Optional[dict] = None
        self.backend = backend
        self.enable_cdef_class = enable_cdef_class
        self.inferencer = self._new_inferencer()
        self.generator = PyxGenerator(
            self.inferencer,
            logger=logger,
            enable_cdef_class=enable_cdef_class,
            uncondition_main_guard=uncondition_main_guard,
        )
        self.logger = logger
        self.absolutize_relative = absolutize_relative
        self.dirname_file_value = dirname_file_value
        self.uncondition_main_guard = uncondition_main_guard
        self.warnings: List[str] = []

    def _log(self, msg: str) -> None:
        if self.logger is not None:
            self.logger.debug(msg)

    def _new_inferencer(self):
        # The Rust backend has its own typing rules (i64 arithmetic).
        if self.backend == "rust":
            return TypeInferencer()
        return ProvenTypes(
            trust_annotations=self.trust_annotations,
            cross_module=self.cross_module,
            cdef_classes=self.enable_cdef_class,
        )

    def _local_signatures(self, tree: ast.Module, path: "Optional[Path]"):
        """C signatures of a sibling module, as this translator would emit it."""
        from .imports import ModuleResolver

        types = ProvenTypes(
            trust_annotations=self.trust_annotations,
            cross_module=False,
            cdef_classes=self.enable_cdef_class,
        )
        if path is not None:
            types.bind_resolver(ModuleResolver(path).collect(tree))
        return types.infer(lower_match(tree)).signatures()

    def translate(
        self,
        source: "str | Path",
        dest: "str | Path | None" = None,
        config: "Config | None" = None,
        *,
        source_text: "str | None" = None,
    ) -> List[Annotation]:
        """Translate *source* to *dest*; return a list of applied annotations.

        If *dest* is ``None`` the resulting source is not written; instead it
        can be obtained from :meth:`result_source`.  ``config`` may supply extra
        Cython prelude declarations (``cdef extern`` / ``cimport``).
        """
        source = Path(source)
        # Keep the real path for resolving imports even when a build supplies
        # transformed source in memory.
        tree = self._parse(source) if source_text is None else ast.parse(source_text, str(source))
        problems: List[str] = []
        if self.backend != "rust":
            problems = free_sizeof(tree)
            tree = lower_match(tree)
        self._log(f"parsed {source} ({len(tree.body)} top-level statements)")

        self.inferencer = self._new_inferencer()

        # Pass 0: resolve imports so numpy / local-module types are recognized.
        from .imports import ModuleResolver

        self.resolver = ModuleResolver(source)
        if self.backend != "rust":
            self.resolver.signature_source = self._local_signatures
        self.resolver.collect(tree)
        for alias, mod in sorted(self.resolver.modules.items()):
            self._log(f"import {alias!r} -> {mod.kind} ({mod.realname})")
        if self.resolver.numpy_direct:
            self._log(f"numpy direct names: {sorted(self.resolver.numpy_direct)}")
        self.inferencer.bind_resolver(self.resolver)

        # Pass 0.5: constant folding + dead-store elimination *before* inference
        # so typed values and loop shapes see already-folded literals.
        tree = fold_constants(tree)
        tree = eliminate_dead_stores(tree)

        # mini-D (embed asset shim): bounded modules have no meaningful
        # ``__file__``, so rewrite ``os.path.dirname(__file__)`` into the
        # virtual asset root handed over from the embed build.
        if self.dirname_file_value is not None:
            tree = rewrite_dirname_file(tree, self.dirname_file_value)

        self.inferencer.infer(tree)
        self._log(
            f"inferred {sum(len(v) for v in self.inferencer.scopes.values())} "
            f"variable/function type bindings across "
            f"{len(self.inferencer.functions)} function scopes; "
            f"{len(self.inferencer.classes)} class(es) analysed"
        )

        if self.backend == "rust":
            # Emitted by ``RustPyO3Backend`` from the inferred tree.
            self._tree = tree
            self._source = ""
            return []

        # Pass 1.5: rewrite index loops over typed arrays into direct iteration.
        tree = iterative_loops(tree, self.inferencer)

        self.generator = PyxGenerator(
            self.inferencer,
            logger=self.logger,
            enable_cdef_class=self.enable_cdef_class,
            resolver=self.resolver,
            source_path=source,
            absolutize_relative=self.absolutize_relative,
            uncondition_main_guard=self.uncondition_main_guard,
        )
        if config is not None:
            self.generator.declared = set(re.findall(r"\w+", config.render_prelude() or ""))
        if self.report_speed:
            self.generator.source_lines = (
                read_lines(source) if source_text is None else source_text.splitlines())
        pyx_source = self.generator.generate(tree)
        self.speed = self.generator.speed
        self.generator.unsupported += problems
        self.generator.warnings += problems

        # Config-provided Cython prelude (cdef extern / cimport) goes first.
        if config is not None and config.render_prelude():
            header, rest = pyx_source.split("\n", 1)
            pyx_source = f"{header}\n{config.render_prelude()}{rest}"
            self._log("prepended config-sourced Cython prelude")

        self.warnings = list(self.generator.warnings)
        if self.warnings:
            self._log(f"{len(self.warnings)} construct(s) left untyped or skipped")
            for w in self.warnings:
                self._log(f"  - {w}")

        self._source = pyx_source
        self._tree = tree

        if dest is not None:
            dest_path = Path(dest)
            self.write(pyx_source, dest_path)
            self._log(f"wrote {dest_path} ({len(pyx_source)} bytes)")

        return list(self.generator.annotations)

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------
    @staticmethod
    def _parse(path: Path) -> ast.Module:
        if not path.exists():
            raise FileNotFoundError(f"source file not found: {path}")
        try:
            # Bytes, not text: honours a BOM and a "# coding:" line.
            return ast.parse(path.read_bytes(), filename=str(path))
        except SyntaxError as exc:
            raise SyntaxError(
                f"cannot parse {path}: {exc.msg} (line {exc.lineno})"
            ) from exc
        except ValueError as exc:  # null bytes, before Python 3.12
            raise SyntaxError(f"cannot parse {path}: {exc}") from exc

    # ------------------------------------------------------------------
    # Output helpers
    # ------------------------------------------------------------------
    @property
    def result_source(self) -> str:
        if not hasattr(self, "_source"):
            raise RuntimeError("no translation has been performed yet")
        return self._source

    @property
    def tree(self) -> Optional[ast.Module]:
        """The (optimized) module AST after the latest :meth:`translate`."""
        return getattr(self, "_tree", None)

    @property
    def result_annotations(self) -> List[Annotation]:
        if not hasattr(self, "generator"):
            return []
        return list(self.generator.annotations)

    @property
    def pxd_files(self) -> "Dict[str, str]":
        """Local-module ``.pxd`` interfaces needed for cimport, alias -> content."""
        if not hasattr(self, "generator"):
            return {}
        return dict(self.generator.pxds)

    @staticmethod
    def write(pyx_source: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(pyx_source, encoding="utf-8")


def translate_file(source: str, dest: str) -> List[Annotation]:
    """Module-level convenience wrapper for ``Translator``."""
    return Translator().translate(source, dest)
