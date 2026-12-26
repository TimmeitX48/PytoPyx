"""AST pass 2: source generation.

``PyxGenerator`` turns the module AST plus the types proven by
:class:`~pytopyx.prover.ProvenTypes` into Cython source.

It does not print Python constructs itself.  The C declarations are planted
into the tree as uniquely named placeholders, the whole module is printed by
the standard library's ``ast.unparse``, and the placeholders are then replaced
by Cython syntax.  Whatever Python statement the module contains is therefore
reproduced completely, including syntax this file knows nothing about.
"""

from __future__ import annotations

import ast
import builtins
import logging
import re
import symtable
from pathlib import Path
from typing import Dict, List, Optional, Set

from .arrays import CASTS, SUPPORT, SUPPORT4
from .boxing import OBJECT_MARK, Boxer
from .libm import support as math_support
from .models import Annotation, TypeInfo
from .parallel import Parallelizer, nogil
from .parallel import support as parallel_support
from .prover import (
    _CTYPE,
    _CYTHON_TYPE_KEYWORDS,
    MAX_EXACT,
    FastBody,
    FuncNode,
    ProvenTypes,
)

#: Compiler directives every generated module starts with.
#:
#: ``infer_types=False``: Cython's own inference turns ``x = -1.5; max(0, x)``
#: into ``0.0``.  ``annotation_typing=False``: Python does not enforce
#: annotations, so neither may the compiled code.
DIRECTIVES = (
    "# cython: language_level=3, infer_types=False, annotation_typing=False"
)


#: added to ``builtins`` by the ``site`` module, unknown to Cython.
_SITE_BUILTINS = frozenset({"exit", "quit", "copyright", "credits", "license", "help", "_"})


def _is_main_guard(test: "ast.AST") -> bool:
    """True when *test* is a classic ``__name__ == "__main__"`` guard.

    Accepts ``==``/``is`` in either order, mirroring the forms CPython's own
    ``runpy``-visible scripts use.  Only the module-level guard qualifies;
    callers are responsible for position checks.
    """
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return False
    if not isinstance(test.ops[0], (ast.Eq, ast.Is)):
        return False
    sides = (test.left, test.comparators[0])
    return any(
        isinstance(a, ast.Name)
        and a.id == "__name__"
        and isinstance(b, ast.Constant)
        and b.value == "__main__"
        for a, b in (sides, sides[::-1])
    )


#: Python identifiers that are reserved words in a ``.pyx`` file.
_CYTHON_RESERVED = frozenset(
    "include ctypedef cdef cpdef cimport DEF IF ELIF ELSE".split()
)


class PyxGenerator:
    """Emit Cython source for a module analysed by :class:`ProvenTypes`.

    :meth:`generate` consumes the tree: it is rewritten in place.
    """

    def __init__(
        self,
        types: ProvenTypes,
        *,
        logger: "Optional[logging.Logger]" = None,
        enable_cdef_class: bool = True,
        resolver: "Optional[object]" = None,
        source_path: "Optional[Path]" = None,
        absolutize_relative: bool = False,
        uncondition_main_guard: bool = False,
        parallel: bool = False,
    ) -> None:
        self.types = types
        self.logger = logger
        self.enable_cdef_class = enable_cdef_class
        #: share loops among threads, see :mod:`pytopyx.parallel`.
        self.parallel = parallel
        self.resolver = resolver
        # Path of the source module being translated; used to resolve relative
        # imports to absolute dotted names in embedded (flattened) builds.
        self.source_path = Path(source_path) if source_path is not None else None
        # When True, ``from .x import y`` is rewritten to ``from pkg.x import y``
        # so flattened/embedded modules resolve without a real package on disk.
        self.absolutize_relative = absolutize_relative
        # When True, a module-level ``if __name__ == "__main__":`` guard is
        # emitted unconditionally (its body runs on import).  Embed builds that
        # enter the entry module by import instead of ``runpy`` rely on this to
        # run ordinary scripts whose top-level block lives behind the guard.
        self.uncondition_main_guard = uncondition_main_guard
        # Names declared by a prelude the caller puts before the module.
        self.declared: Set[str] = set()
        self.annotations: List[Annotation] = []
        self.warnings: List[str] = []
        # Identifiers of the source that no Cython version accepts.
        self.reserved: List[str] = []
        # .pxd interface files needed for cross-module cimport: alias -> content.
        self.pxds: Dict[str, str] = {}
        self._decls: List[str] = []

    def _log(self, msg: str) -> None:
        if self.logger is not None:
            self.logger.debug(msg)

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------
    def generate(self, tree: ast.Module) -> str:
        self.annotations = []
        self.warnings = []
        self.pxds = {}
        self._decls = []
        self._support = self._narrow = False
        self._shared_loops = 0
        self._parallel_helpers: Set[str] = set()
        self._warn_reserved(tree)
        # Import plans are keyed by the identity of the original nodes.
        unknown = self._unknown_names(tree)
        plans = {
            i: self.types.cimports[id(s)]
            for i, s in enumerate(tree.body)
            if id(s) in self.types.cimports
        }
        for i, modules in plans.items():
            tree.body[i] = self._cimport(tree.body[i], modules)
        boxer = Boxer(self.types)
        tree = boxer.visit(tree)
        self._functions_and_classes(tree, "")
        self._imports(tree)
        if unknown:
            # Never executed; tells Cython these are module globals that will
            # be looked up at run time (and raise NameError if missing).
            dead = [ast.Assign([ast.Name(n, ast.Store())], ast.Constant(None)) for n in unknown]
            never = ast.parse("__name__ is None", mode="eval").body
            tree.body.append(ast.If(never, dead, []))
        if self.uncondition_main_guard:
            self._flatten_main_guard(tree)
        support = SUPPORT if self._support else ""
        if self._narrow:
            support += SUPPORT4
        if boxer.math:
            math = math_support(boxer.math)
            support += ("\n" if support else "") + math
        if self._shared_loops:
            support = nogil(support) + parallel_support(
                self._parallel_helpers, math if boxer.math else "")
        if support:
            at = 1 if ast.get_docstring(tree, clean=False) is not None else 0
            while at < len(tree.body) and (
                isinstance(tree.body[at], ast.ImportFrom)
                and tree.body[at].module == "__future__"
            ):
                at += 1
            tree.body.insert(at, self._line(support))
        ast.fix_missing_locations(tree)
        return f"{DIRECTIVES}\n{self._finish(ast.unparse(tree))}\n"

    # ------------------------------------------------------------------
    # Placeholders
    # ------------------------------------------------------------------
    def _slot(self, text: str) -> int:
        self._decls.append(text)
        return len(self._decls) - 1

    def _line(self, text: str) -> ast.stmt:
        """A statement printed as the Cython line *text*."""
        return ast.Expr(ast.Name(f"__ptp_line_{self._slot(text)}__", ast.Load()))

    def _finish(self, source: str) -> str:
        """Replace the placeholders by Cython syntax."""
        def slot(m: "re.Match") -> str:
            return self._decls[int(m.group(1))]

        source = re.sub(r"__ptp_line_(\d+)__", slot, source)
        source = re.sub(r"(?:def|class) __ptp_head_(\d+)__", slot, source)
        source = re.sub(r"__ptp_arg_(\d+)__", slot, source)
        for mark, cast in {OBJECT_MARK: "<object>", **CASTS}.items():
            source = source.replace(mark + "(", cast + "(")
        return source

    def _annotate(self, name: str, ctype: str, why: str, scope: str, kind: str) -> str:
        self.annotations.append(Annotation(name, ctype, why, scope, kind))
        return f"  # inferred: {ctype} ({why})"

    # ------------------------------------------------------------------
    # Functions and classes
    # ------------------------------------------------------------------
    def _functions_and_classes(self, node: ast.AST, scope: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, FuncNode):
                self._function(child)
                self._functions_and_classes(child, child._ptp_facts.qual)
            elif isinstance(child, ast.ClassDef):
                self._class(child, scope or "<module>")
                self._functions_and_classes(child, child.name)
            else:
                if isinstance(child, ast.Lambda):
                    self._shield_params(child.args, {})
                self._functions_and_classes(child, scope)

    def _shield_params(self, args: ast.arguments, typed: Dict[str, str]) -> None:
        for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            ctype = typed.get(a.arg)
            if ctype is None and a.arg in _CYTHON_TYPE_KEYWORDS:
                ctype = "object"
            if ctype is not None:
                a.arg = f"__ptp_arg_{self._slot(f'{ctype} {a.arg}')}__"
                a.annotation = None

    def _function(self, node) -> None:
        facts = node._ptp_facts
        qual = facts.qual
        for name, ctype in facts.typed_args.items():
            self._annotate(name, ctype, "explicit annotation 'float'", qual, "arg")
        self._shield_params(node.args, facts.typed_args)

        decls = []
        for name, kind in facts.kinds.items():
            if name in facts.typed_args:
                continue
            info: TypeInfo = facts.infos[name]
            comment = self._annotate(
                name, _CTYPE[kind], info.reason, qual,
                "loop_var" if kind == "index" else "cdef",
            )
            decls.append(self._line(f"cdef {_CTYPE[kind]} {name}{comment}"))
        at = 1 if ast.get_docstring(node, clean=False) is not None else 0
        declared = set(facts.kinds)
        if self.parallel:
            decls += self._share_loops(facts)
        for fast in facts.fast_bodies:
            decls += self._fast_body(fast, qual, declared, skip=at)
        self._support |= bool(facts.fast_arrays)
        self._narrow |= any(f.narrow for f in facts.fast_arrays)
        node.body[at:at] = decls

        if facts.as_cpdef:
            ret = "double " if facts.returns_float else ""
            node.name = f"__ptp_head_{self._slot(f'cpdef {ret}{node.name}')}__"
            node.returns = None
            self._annotate(
                qual, ret.strip() or "object", "function return value", qual, "cpdef"
            )
            self._log(f"function '{qual}' emitted as 'cpdef'")
        elif not (
            facts.kinds or facts.fast_bodies or facts.object_counters
        ) and self._returns_value(node):
            self.warnings.append(f"function '{qual}': nothing could be typed")

    def _share_loops(self, facts) -> List[ast.stmt]:
        """Let threads run loops of the bodies without index checks."""
        shadow = facts.shadow
        worker = Parallelizer(
            lambda name: self.types.is_builtin(name) and name not in shadow, self._line)
        typed = {n: "float" for n, c in facts.typed_args.items() if c == "double"}
        for fast in facts.fast_bodies:
            twin = fast.twin
            if twin is not None:
                kinds = {**typed, **twin.facts.kinds, **dict.fromkeys(fast.tags, "npi4")}
                worker.body(twin.node.body, kinds, twin.renamed)
        if worker.count:
            self._shared_loops += worker.count
            self._parallel_helpers |= worker.helpers
            self._log(f"function '{facts.qual}': {worker.count} parallel loop(s)")
        return [self._line(d) for d in worker.decls]

    def _fast_body(
        self, fast: FastBody, qual: str, declared: Set[str], skip: int
    ) -> List[ast.stmt]:
        """Declarations and the ``if`` that runs *fast* when it applies."""
        out: List[ast.stmt] = []
        shared = {n: n for n in fast.facts.kinds if n not in declared | set(fast.renamed)}
        names = [(fast, *item) for item in {**fast.renamed, **shared}.items()]
        if fast.twin is not None:
            names += [(fast.twin, *item) for item in fast.twin.renamed.items()]
        for body, cvar, name in names:
            declared.add(cvar)
            kind = body.facts.kinds[cvar]
            comment = self._annotate(
                name, _CTYPE[kind], body.facts.infos[cvar].reason, qual,
                "loop_var" if kind == "index" and name not in fast.checks else "cdef",
            )
            out.append(self._line(f"cdef {_CTYPE[kind]} {cvar}{comment}"))
        if fast.tags:
            out.append(self._line(f"cdef int {', '.join(fast.tags)}"))
        small = "type({0}) is int and -%d <= {0} <= %d" % (MAX_EXACT, MAX_EXACT)
        tests = {
            "float": "type({0}) is float",
            "int": small,
            "number": f"(type({{0}}) is float or {small})",
        }
        whole = " and ".join(tests.get(t, t).format(n) for n, (_, t) in fast.checks.items())
        body = self._checked_body(fast, skip)
        if fast.twin is not None:
            test = " and ".join(t.format(n) for n, (_, t) in fast.twin.checks.items() if t)
            inner = self._checked_body(fast.twin, skip)
            body.insert(0, self._if(test, inner))
        out.append(self._if(whole, body))
        return out

    @staticmethod
    def _if(test: str, body: List[ast.stmt]) -> ast.If:
        return ast.If(ast.parse(test, mode="eval").body, body, [])

    def _checked_body(self, fast: FastBody, skip: int) -> List[ast.stmt]:
        """*fast* with its C copies of the arguments."""
        copies = [ast.parse(f"{c} = {n}").body[0] for n, (c, _) in fast.checks.items()]
        body = fast.node.body[skip:]
        if fast.falls_through:
            body.append(ast.Return(None))
        if fast.conditions:
            body = [self._if(" and ".join(fast.conditions), body)]
        return copies + body

    @staticmethod
    def _returns_value(node) -> bool:
        return any(
            isinstance(n, ast.Return)
            and n.value is not None
            and not (isinstance(n.value, ast.Constant) and n.value.value is None)
            for n in ast.walk(node)
        )

    def _class(self, node: ast.ClassDef, scope: str) -> None:
        info = node._ptp_class
        if not (self.enable_cdef_class and info.eligible):
            self.warnings.append(f"class '{node.name}': {info.reason}")
            self._log(f"class '{node.name}' kept as plain 'class' ({info.reason})")
            return
        lines = [
            self._line(
                f"cdef public {ctype} {attr}"
                f"  # inferred: {ctype} ({info.attr_reasons[attr]})"
            )
            for attr, ctype in sorted(info.attrs.items())
        ]
        # Keep instances as flexible as ordinary Python objects.
        lines += [self._line("cdef dict __dict__"), self._line("cdef object __weakref__")]
        at = 1 if ast.get_docstring(node, clean=False) is not None else 0
        node.body[at:at] = lines
        self._annotate(node.name, "cdef class", info.reason, scope, "cdef_class")
        node.name = f"__ptp_head_{self._slot(f'cdef class {node.name}')}__"

    # ------------------------------------------------------------------
    # Imports
    # ------------------------------------------------------------------
    def _cimport(self, node: ast.stmt, modules: List[str]) -> ast.stmt:
        from .pxd import render_pxd_from_signatures

        for module in modules:
            sigs = self.resolver.local_signatures(module)
            self.pxds[module] = render_pxd_from_signatures(sigs)
            self._log(f"cimport local module '{module}'")
        # ``import m`` -> ``cimport m``; ``from m import f`` -> ``... cimport f``
        return self._line(ast.unparse(node).replace("import ", "cimport ", 1))

    def _imports(self, tree: ast.Module) -> None:
        if not (self.absolutize_relative and self.source_path is not None):
            return
        from .imports import resolve_relative

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                node.module = resolve_relative(
                    node.module or "", node.level, self.source_path
                )
                node.level = 0

    def _flatten_main_guard(self, tree: ast.Module) -> None:
        body: List[ast.stmt] = []
        for stmt in tree.body:
            if isinstance(stmt, ast.If) and _is_main_guard(stmt.test):
                self._log("unconditioned the `if __name__ == '__main__'` guard")
                body.extend(stmt.body)
            else:
                body.append(stmt)
        tree.body = body

    def _unknown_names(self, tree: ast.Module) -> List[str]:
        """Names read somewhere but bound nowhere in the module.

        Python resolves them when the line runs (they may be injected through
        ``globals()``, come from ``site`` like ``exit``, or never be reached);
        Cython refuses to compile the module.
        """
        if self.types.star_import:
            return []
        read, bound = set(), set()

        def scan(table) -> None:
            top = table.get_type() == "module"
            for s in table.get_symbols():
                if not (top or s.is_global()):
                    continue
                if s.is_referenced():
                    read.add(s.get_name())
                if s.is_assigned() or s.is_imported() or s.is_namespace():
                    bound.add(s.get_name())
            for child in table.get_children():
                scan(child)

        scan(symtable.symtable(ast.unparse(tree), "<module>", "exec"))
        known = set(dir(builtins)) - _SITE_BUILTINS
        return sorted(
            n for n in read - bound - known - self.declared
            if not (n.startswith("__") and n.endswith("__"))
        )

    def _warn_reserved(self, tree: ast.Module) -> None:
        used = set()
        for n in ast.walk(tree):
            for field in ("id", "attr", "arg", "name"):
                value = getattr(n, field, None)
                if isinstance(value, str) and value in _CYTHON_RESERVED:
                    used.add(value)
        self.reserved = sorted(used)
        for name in self.reserved:
            self.warnings.append(
                f"identifier '{name}' is a reserved word in Cython; rename it"
            )
