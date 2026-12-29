"""AST pass 1: static type inference.

``TypeInferencer`` walks a freshly parsed module AST and produces, for every
scope, a mapping ``{variable name -> TypeInfo}`` describing what Cython type
(if any) we can safely assign to each symbol.

Scope model
-----------
A "scope" is identified by the qualname of the function that owns it (the
module itself is ``"<module>"``). We keep a stack of scopes as we recurse into
nested function definitions, so the outermost pass records module-level
decorators. All inference for functions is done inside a *separate, dedicated*
visitor ``_FunctionAnalyzer`` that is spawned per ``ast.FunctionDef``; this
keeps argument/return inference isolated from general assignment inference.

Determinism
-----------
The visitor is deterministic: it resolves the type of a name the first time a
binding is seen and keeps that as the canonical type (first-writer-wins), which
matches the common single-type-per-name Cython convention.
"""

from __future__ import annotations

import ast
import operator
from typing import TYPE_CHECKING, Dict, List, Optional, Set, Tuple

from .imports import NUMPY_ARRAY_FUNCS
from .models import ClassInfo, FunctionInfo, TypeInfo

if TYPE_CHECKING:
    from .imports import ModuleResolver

_LITERAL_CYTHON = {
    int: "int",
    float: "double",
    bool: "bint",
    str: "str",
    bytes: "bytes",
    complex: "complex",
}

# Builtin str methods whose return type is fixed regardless of input: the
# mapping is method-name -> fixed Cython result type.
_STR_FIXED_RESULT = {
    "upper": "str",
    "lower": "str",
    "strip": "str",
    "lstrip": "str",
    "rstrip": "str",
    "capitalize": "str",
    "title": "str",
    "swapcase": "str",
    "casefold": "str",
    "splitlines": "list",
    "center": "str",
    "zfill": "str",
    "startswith": "bint",
    "endswith": "bint",
    "isalnum": "bint",
    "isalpha": "bint",
    "isdecimal": "bint",
    "isdigit": "bint",
    "isidentifier": "bint",
    "islower": "bint",
    "isnumeric": "bint",
    "isspace": "bint",
    "istitle": "bint",
    "isupper": "bint",
}

# numpy dtype name -> Cython scalar used for typed memoryviews.  Only dtypes
# whose memory format has an exact, portable Cython scalar are listed; the
# default int64 cannot be represented as ``long`` on Windows/MSVC (``long`` is
# 32-bit), so anything not listed is deliberately left un-annotated.
_DTYPE_TO_CYTHON = {
    "float16": "float",
    "float32": "float",
    "float64": "double",
    "double": "double",
    "float": "double",
    "int32": "int",
}


def _is_str_binop(node: ast.BinOp) -> bool:
    """Return True for ``str + str`` concatenation."""
    if isinstance(node.op, ast.Add):
        for side in (node.left, node.right):
            if isinstance(side, ast.Constant) and isinstance(side.value, str):
                return True
    return False


def _is_str_like(node: ast.AST) -> bool:
    """Heuristic: is *node* a string (literal or obvious string expr)?"""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    return False


_INT32_MIN = -(2**31)
_INT32_MAX = 2**31 - 1


# Int-int binary ops whose constant operands we can evaluate to judge overflow,
# dispatched to the stdlib ``operator`` module instead of ``eval``.
_BINOP_COMPUTE = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}


def _int32_overflow(value: int) -> bool:
    """True when an ``int`` value cannot fit a Cython ``int`` (signed 32-bit)."""
    return value < _INT32_MIN or value > _INT32_MAX


def _binop_int_overflow(node: ast.BinOp) -> bool:
    """True when an int-int ``BinOp`` is provably not a safe 32-bit ``int``.

    Only *constant* operands can be judged; a ``Name`` operand keeps the
    optimistic ``int`` typing (the programmer's runtime values are their
    responsibility).  This guards the dangerous silent cases of e.g.
    ``cdef int BIG = 10 ** 15`` (overflow) and ``cdef int f = 10 ** -2``
    (which is a Python ``float``, not an int).
    """
    def const_int(value: ast.AST) -> bool:
        if (
            isinstance(value, ast.Constant)
            and isinstance(value.value, int)
            and not isinstance(value.value, bool)
        ):
            return True
        if (
            isinstance(value, ast.UnaryOp)
            and isinstance(value.op, ast.USub)
            and isinstance(value.operand, ast.Constant)
            and isinstance(value.operand.value, int)
            and not isinstance(value.operand.value, bool)
        ):
            return True
        return False

    def int_value(value: ast.AST) -> int:
        """Extract the constant int value, honouring a leading ``USub``."""
        if isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub):
            return -value.operand.value
        return value.value

    if not (const_int(node.left) and const_int(node.right)):
        return False

    op = type(node.op)
    if op not in _BINOP_COMPUTE:
        return False
    try:
        # Operands are constant ints, so compute directly -- no eval needed.
        value = _BINOP_COMPUTE[op](int_value(node.left), int_value(node.right))
    except Exception:
        return False
    if isinstance(value, float):
        return True  # e.g. 10 ** -2 -> 0.01: not an int, do not type it as one
    return isinstance(value, int) and _int32_overflow(value)


def _pow_can_type(node: ast.BinOp) -> bool:
    """Whether a ``**`` expression is safe to emit as a C-typed value.

    Cython computes ``int ** int`` through the C ``pow()`` and returns a
    floating-point result, so ``2 ** -2`` under a ``cdef int`` silently
    truncates ``0.25`` to ``0``; a negative *base* with a fractional exponent
    similarly turns NaN (C) where Python yields a complex number.  Typing is
    kept only for an exponent that is a non-negative integer constant, or for
    an entirely constant, provably non-negative ``<base> ** <exponent>`` pair
    (e.g. ``4 ** 0.5``).
    """
    exp = node.right
    if (
        isinstance(exp, ast.Constant)
        and isinstance(exp.value, int)
        and not isinstance(exp.value, bool)
        and exp.value >= 0
    ):
        return True
    base = node.left
    if (
        isinstance(exp, ast.Constant)
        and isinstance(base, ast.Constant)
        and isinstance(base.value, (int, float))
        and not isinstance(base.value, bool)
        and base.value >= 0
    ):
        return True
    return False


def _memoryview_info(cython_type: str) -> "Optional[Tuple[str, int]]":
    """For a ``double[:]``-style Cython type return ``(element, ndim)``.

    Anything that is not a plain typed memoryview (Python container types,
    C types with angle brackets, function/class are irrelevant here) yields
    ``None``.
    """
    if ":" not in cython_type or "<" in cython_type or ")" in cython_type:
        return None
    base, _, rest = cython_type.partition("[")
    base = base.strip()
    if not base or base in ("list", "tuple", "dict", "set") or ":" not in rest:
        return None
    return base, rest.count(":")


def _returns_in(func: ast.AST) -> list:
    """``return`` nodes inside *func*, without crossing nested defs/classes.

    ``ast.walk`` descends into nested ``def``/``class`` bodies, whose returns
    belong to a different scope and would contaminate the outer function's
    return type.  Lambdas cannot contain ``return``, so they need no handling.
    """
    found: list = []

    def walk(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(child, ast.Return) and child.value is not None:
                found.append(child)
            else:
                walk(child)

    walk(func)
    return found


class TypeInferencer(ast.NodeVisitor):
    """Collect bidirectional type hints for variables and functions."""

    def __init__(self) -> None:
        self.scopes: Dict[str, Dict[str, TypeInfo]] = {"<module>": {}}
        self.functions: Dict[str, Dict[str, FunctionInfo]] = {"<module>": {}}
        self.classes: Dict[str, "ClassInfo"] = {}
        self._stack: List[str] = ["<module>"]
        # Every function name referenced at module scope (or at module level
        # via assignments / direct calls).  Used to decide cdef vs cpdef.
        self._module_level_refs: Set[str] = set()
        # Track Name nodes seen at module scope to populate _module_level_refs.
        self._scope_stack_depth: int = 1  # 1 = module scope
        # Optional import resolver (see pytopyx.imports); None disables
        # import-derived inference.
        self.resolver: Optional["ModuleResolver"] = None

    def bind_resolver(self, resolver) -> "TypeInferencer":
        """Attach an import resolver for numpy/local-module recognition."""
        self.resolver = resolver
        return self

    @property
    def current_scope(self) -> str:
        return self._stack[-1]

    def infer(self, tree: ast.Module) -> "TypeInferencer":
        """Run analysis and return self for chaining."""
        self._scan_module_level_names(tree)
        self.visit(tree)
        return self

    def type_of(self, scope_id: str, name: str) -> Optional[TypeInfo]:
        return self.scopes.get(scope_id, {}).get(name)

    def function_of(self, scope_id: str, name: str) -> Optional[FunctionInfo]:
        return self.functions.get(scope_id, {}).get(name)

    # ------------------------------------------------------------------
    # Module-level pre-scan: identify which names are used at module scope.
    # ------------------------------------------------------------------
    def _scan_module_level_names(self, tree: ast.Module) -> None:
        for stmt in tree.body:
            if isinstance(stmt, ast.FunctionDef):
                self._module_level_refs.add(stmt.name)
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        self._module_level_refs.add(target.id)

    # ------------------------------------------------------------------
    # General traversal
    # ------------------------------------------------------------------
    def visit_Module(self, node: ast.Module) -> None:
        for child in node.body:
            self.visit(child)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        # Visit methods first so their arguments are typed and visible.  The
        # class analysis pass then classifies ``self.<attr> = <value>``
        # assignments against each method's scope.
        self._stack.append(f"<class:{node.name}>")
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._visit_func(stmt)
            elif not isinstance(stmt, ast.ClassDef):
                self.visit(stmt)

        info = _ClassAnalyzer(self).analyze(node)
        self.classes[node.name] = info

        # Re-classify method returns now that the class attributes are known,
        # so ``return self.x + self.y`` gains a type.  classify_return only
        # overwrites when a type is found, so nothing is lost.
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _FunctionAnalyzer(self).classify_return(
                    stmt, f"<class:{node.name}>", stmt.name
                )

        self._stack.pop()

    def visit_Assign(self, node: ast.Assign) -> None:
        value_type = self._classify_value(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self._set_var(target.id, value_type)
                self._promote_on_reassign(target.id, value_type)

    def _promote_on_reassign(self, name: str, value_type) -> None:
        """Upgrade ``int -> double`` when a double flows back into a name.

        Python ``total = total + a[i]`` produces a float whenever ``a[i]`` is
        float, so a stale ``cdef int total`` would truncate (or, as Cython
        reports it, refuse ``double -> int``).  ``_set_var`` is first-write-wins
        on purpose; this is the one direction where later writes must upgrade.
        Never downgrades ``double -> int``.
        """
        if value_type is None or value_type.cython_type != "double":
            return
        scope = self.scopes.setdefault(self.current_scope, {})
        cur = scope.get(name)
        if cur is not None and cur.cython_type == "int":
            scope[name] = TypeInfo(
                "double",
                "upgraded to double: an int name was reassigned from a float expression",
            )

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            cython_type = self._cython_from_annotation(node.annotation)
            if cython_type:
                self._set_var(
                    node.target.id,
                    TypeInfo(
                        cython_type=cython_type,
                        reason=f"explicit annotation '{ast.unparse(node.annotation)}'",
                    ),
                )

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        # Python semantics: ``int += float`` produces a float, so an
        # accumulator that started as ``int`` must be upgraded to double once
        # a floating-point value flows into it.  Stored write-wins of
        # ``_set_var`` are bypassed here on purpose.
        if isinstance(node.target, ast.Name):
            value_t = self._classify_value(node.value)
            target_scope = self.scopes.setdefault(self.current_scope, {})
            cur = target_scope.get(node.target.id)
            if cur is not None and cur.cython_type == "int":
                op = node.op
                if (
                    isinstance(op, (ast.Add, ast.Sub, ast.Mult, ast.Mod))
                    and value_t is not None
                    and value_t.cython_type == "double"
                ) or isinstance(op, ast.Div):
                    target_scope[node.target.id] = TypeInfo(
                        "double",
                        "accumulator upgraded to double (int += float is float)",
                    )
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        if isinstance(node.target, ast.Name):
            if _is_range_call(node.iter):
                self._set_var(
                    node.target.id,
                    TypeInfo("int", "loop variable of range()"),
                )
        self.generic_visit(node)

    def visit_While(self, node: ast.While) -> None:
        self.generic_visit(node)

    # ------------------------------------------------------------------
    # Function definitions
    # ------------------------------------------------------------------
    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        parent = self.current_scope
        is_nested = parent != "<module>"
        qual = node.name

        # Register in parent scope.
        parent_fn = self.functions.setdefault(parent, {})
        parent_fn[qual] = FunctionInfo(is_nested=is_nested)

        self._stack.append(qual)

        # Phase 1: classify the arguments.  This also writes the argument
        # types into the function's scope so that local variables assigned
        # from them (e.g. `total = a + b`) can be typed correctly below.
        analyzer = _FunctionAnalyzer(self)
        analyzer.classify_args(node, parent, qual)

        # Phase 2: walk the body.  Local-variable types and nested-function
        # records are now populated with the argument types visible.
        for stmt in node.body:
            self.visit(stmt)

        # Phase 3: classify the return value once locals are fully known.
        analyzer.classify_return(node, parent, qual)

        self._stack.pop()

    # ------------------------------------------------------------------
    # Value classification helpers
    # ------------------------------------------------------------------
    def _set_var(self, name: str, info: Optional[TypeInfo]) -> None:
        if info is None:
            return
        scope = self.scopes.setdefault(self.current_scope, {})
        if name not in scope:
            scope[name] = info

    def _classify_value(
        self, node: ast.AST, scope: "Optional[str]" = None
    ) -> Optional[TypeInfo]:
        if isinstance(node, ast.Constant) and node.value is not None:
            pytype = type(node.value)
            cytype = _LITERAL_CYTHON.get(pytype)
            if cytype:
                if pytype is int and _int32_overflow(node.value):
                    return None
                return TypeInfo(cytype, f"literal of type {pytype.__name__}")

        if isinstance(node, ast.Name):
            scope = scope or self.current_scope
            ti = self.scopes.get(scope, {}).get(node.id)
            if ti and not ti.tentative:
                return TypeInfo(ti.cython_type, f"copy of '{node.id}'")

        if isinstance(node, ast.BinOp):
            return self._classify_binop(node, scope)

        if isinstance(node, ast.Subscript):
            return self._classify_subscript(node, scope)

        if isinstance(node, ast.UnaryOp) and isinstance(
            node.op, (ast.USub, ast.UAdd)
        ):
            inner = node.operand
            if isinstance(inner, ast.Constant):
                if isinstance(inner.value, int) and not isinstance(inner.value, bool):
                    if _int32_overflow(inner.value):
                        return None
                    return TypeInfo("int", "unary minus of int literal")
                if isinstance(inner.value, float):
                    return TypeInfo("double", "unary minus of float literal")

        if isinstance(node, ast.Call):
            return self._classify_call(node)

        if isinstance(node, ast.Attribute):
            # self.<attr> -> the class's inferred attribute type.
            if isinstance(node.value, ast.Name) and node.value.id == "self":
                ci = self._current_class_info()
                if ci is not None and node.attr in ci.attrs:
                    return TypeInfo(
                        ci.attrs[node.attr],
                        f"instance attribute 'self.{node.attr}'",
                    )

        if isinstance(node, (ast.List, ast.Tuple)):
            return self._classify_sequence(node)

        if isinstance(node, ast.Compare):
            return TypeInfo("bint", "boolean comparison result")

        return None

    def _classify_subscript(
        self, node: ast.Subscript, scope: "Optional[str]" = None
    ) -> Optional[TypeInfo]:
        """Typing of ``a[i]``-style subscripting.

        For a typed memoryview the element (or produced row/slice view) type
        is derived from the declared Cython type:
          * ``a[i]``      of ``double[:]``   -> double
          * ``mat[i, j]`` of ``double[:, :]`` -> double
          * ``mat[i]``    of ``double[:, :]`` -> double[:]  (row view)
          * ``a[1:3]``    of ``double[:]``   -> double[:]  (view slice)
        Arrays are only typed when their name is already typed in scope, so
        no spurious ``X[:]`` conversions are ever emitted.
        """
        base = node.value
        if isinstance(base, ast.Attribute) and base.attr == "shape":
            arr_t = self._classify_value(base.value, scope)
            if arr_t and _memoryview_info(arr_t.cython_type):
                return TypeInfo("int", "element of an array shape tuple")

        if not isinstance(base, (ast.Name, ast.Attribute)):
            return None
        base_t = self._classify_value(base, scope)
        if base_t is None or not base_t.cython_type:
            return None
        cytype = base_t.cython_type
        if cytype in ("str", "bytes"):
            return TypeInfo(cytype, f"single {cytype} by index")

        mv = _memoryview_info(cytype)
        if mv is None:
            return None
        elem, ndim = mv

        slice_parts = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        if any(isinstance(part, ast.Slice) for part in slice_parts):
            view = f"{elem}[{', '.join(':' for _ in range(ndim))}]"
            return TypeInfo(view, f"view slice of a typed {elem} array")
        index_dims = len(slice_parts)
        if index_dims >= ndim:
            return TypeInfo(elem, f"element of a typed {elem} array")
        view = f"{elem}[{', '.join(':' for _ in range(ndim - index_dims))}]"
        return TypeInfo(view, f"row view of a typed {elem} array")

    def _current_class_info(self) -> "Optional[ClassInfo]":
        """Return the ClassInfo for the innermost enclosing class, if any."""
        for scope in reversed(self._stack):
            if scope.startswith("<class:"):
                return self.classes.get(scope[len("<class:"):-1])
        return None

    def _classify_binop(
        self, node: ast.BinOp, scope: "Optional[str]" = None
    ) -> Optional[TypeInfo]:
        if _is_str_binop(node):
            return TypeInfo("str", "string concatenation")
        if isinstance(node.op, ast.Pow) and not _pow_can_type(node):
            return None
        lt = self._classify_value(node.left, scope)
        rt = self._classify_value(node.right, scope)
        l = lt.cython_type if lt else None
        r = rt.cython_type if rt else None
        if l is None and r is not None:
            return self._one_sided_binop(node.right, node.left, r, node.op)
        if r is None and l is not None:
            return self._one_sided_binop(node.left, node.right, l, node.op)
        types = {l, r}
        if types == {"int"}:
            if isinstance(node.op, ast.Div):
                return TypeInfo("double", "floating-point division of integers")
            if _binop_int_overflow(node):
                return None
            return TypeInfo("int", "integer arithmetic")
        if "double" in types or "float" in types:
            return TypeInfo("double", "floating-point arithmetic")
        if types == {"str"} and isinstance(node.op, ast.Add):
            return TypeInfo("str", "string concatenation")
        return None

    def _one_sided_binop(
        self,
        typed_side: ast.AST,
        untyped_side: ast.AST,
        ctype: str,
        op: ast.operator,
    ) -> Optional[TypeInfo]:
        """Promote a BinOp when exactly one operand's type is known.

        This is only sound when the *typed* side is a scalar Name/literal and
        the *untyped* side is a plain variable-like slot (a bare name or a
        ``self.<attr>`` reference).  Anything else (``Path(...) / 'frontend'``,
        ``obj.value / 2``) is very likely an object expression and must not be
        promoted to a scalar type.
        """
        if not isinstance(typed_side, (ast.Name, ast.Constant)):
            return None
        if not isinstance(untyped_side, ast.Name) and not (
            isinstance(untyped_side, ast.Attribute)
            and isinstance(untyped_side.value, ast.Name)
            and untyped_side.value.id == "self"
        ):
            return None
        if ctype in ("int", "double", "float"):
            if ctype == "int" and isinstance(op, ast.Div):
                return TypeInfo("double", "floating-point division on a typed operand")
            return TypeInfo(ctype, "arithmetic on a typed operand")
        if ctype == "str" and isinstance(op, ast.Add):
            return TypeInfo("str", "string concatenation with a typed operand")
        return None

    def _is_typed_str(self, node: ast.AST) -> bool:
        """True when *node* statically evaluates to a ``str``."""
        if _is_str_like(node):
            return True
        ti = self._classify_value(node)
        return bool(ti and ti.cython_type == "str")

    def _reduce_eltype(self, node: ast.AST) -> "tuple[Optional[str], str]":
        """Scalar element Cython type + container kind of a typed container.

        Used to type builtin reductions (``sum``/``min``/``max``).  Only
        numeric containers whose element type we can pin down are accepted so we
        never annotate a reduction over content we cannot prove numeric:

          * a typed memoryview (``double[:]``, ``int[:]``, ...) yields its
            declared scalar type (kind ``"memoryview"``);
          * a homogeneous list/tuple of int/float literals yields ``int`` /
            ``double`` (kind ``"list"`` or ``"tuple"``).

        Returns ``(None, "")`` when the element type is not statically known.
        """
        if isinstance(node, (ast.List, ast.Tuple)):
            kind = "list" if isinstance(node, ast.List) else "tuple"
            elts = getattr(node, "elts", [])
            if not elts:
                return None, ""
            pytypes = {
                type(e.value)
                for e in elts
                if isinstance(e, ast.Constant)
                and e.value is not None
                and not isinstance(e.value, bool)
            }
            if len(pytypes) == 1:
                (pt,) = pytypes
                if pt in (int, float):
                    return _LITERAL_CYTHON.get(pt), kind
            return None, ""
        ti = self._classify_value(node)
        if not ti or not ti.cython_type:
            return None, ""
        mvi = _memoryview_info(ti.cython_type)
        if mvi is not None:
            elem = mvi[0]
            if elem in ("int", "double", "float"):
                return elem, "memoryview"
            return None, ""
        if ti.cython_type in ("list", "tuple"):
            return None, ""
        return None, ""

    def _classify_call(self, call: ast.Call) -> Optional[TypeInfo]:
        func = call.func
        if isinstance(func, ast.Name):
            if func.id in ("int",):
                return TypeInfo("int", "explicit int() cast")
            if func.id in ("float",):
                return TypeInfo("double", "explicit float() cast")
            if func.id in ("abs",) and call.args:
                arg_t = self._classify_value(call.args[0])
                if arg_t and arg_t.cython_type in ("int", "double", "float"):
                    return TypeInfo(
                        arg_t.cython_type,
                        f"abs() of a typed {arg_t.cython_type} value",
                    )
            if func.id in ("sum", "min", "max") and call.args:
                el_type, container = self._reduce_eltype(call.args[0])
                if el_type is None:
                    return None
                result = "double" if el_type == "float" else el_type
                if func.id == "sum" and (
                    el_type == "int" and container in ("list", "tuple")
                ):
                    # ``sum([...])`` over Python int literals can overflow int32
                    # at runtime (each literal fits, the tally may not), so a
                    # ``cdef int`` would silently truncate.  Leave it untyped.
                    return None
                return TypeInfo(
                    result,
                    f"{func.id}() of a typed {el_type}-element {container}",
                )
            if func.id in ("len",) and call.args:
                arg_t = self._classify_value(call.args[0])
                if arg_t and arg_t.cython_type:
                    if (
                        arg_t.cython_type in ("str", "bytes", "list", "tuple", "dict")
                        or _memoryview_info(arg_t.cython_type) is not None
                    ):
                        return TypeInfo(
                            "int",
                            f"len() of a typed {arg_t.cython_type} container",
                        )
            if func.id in ("str",):
                return TypeInfo("str", "explicit str() cast")
            # from numpy import zeros -> zeros(...)
            if self.resolver is not None:
                npf = self.resolver.numpy_direct_name(func.id)
                if npf in NUMPY_ARRAY_FUNCS:
                    return self._classify_numpy_call(call, npf)
                # from helpers import compute; compute(...)
                ret = self.resolver.local_function_return(func.id, func.id)
                if ret:
                    return TypeInfo(
                        ret,
                        f"return value of {func.id}() imported from a local module",
                    )
            # local_module.func() -> reuse imported signature
            return None
        if isinstance(func, ast.Attribute):
            # str method calls on a str-typed receiver: s.upper() -> str, etc.
            if func.attr in _STR_FIXED_RESULT and self._is_typed_str(func.value):
                return TypeInfo(
                    _STR_FIXED_RESULT[func.attr],
                    f"str method '{func.attr}()'",
                )
            # np.zeros(...) or numpy.arange(...)
            owner = func.value
            if isinstance(owner, ast.Name) and self.resolver is not None:
                if self.resolver.is_numpy_module(owner.id):
                    if func.attr in NUMPY_ARRAY_FUNCS:
                        return self._classify_numpy_call(call, func.attr)
                # local cross-module call: helpers.compute(...)
                if self.resolver.modules.get(owner.id) is not None:
                    ret = self.resolver.local_function_return(owner.id, func.attr)
                    if ret:
                        return TypeInfo(
                            ret,
                            f"return value of {owner.id}.{func.attr}() from local module",
                        )
        return None

    def _dtype_name_from_kw(self, value: ast.AST) -> Optional[str]:
        """Extract a dtype name from ``dtype=...`` (``np.float32``, ``float``,
        ``dtype='int64'``)."""
        if isinstance(value, ast.Name):
            return value.id
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
        if isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name):
            owner = value.value.id
            if self.resolver is not None:
                if self.resolver.is_numpy_module(owner):
                    return value.attr
            elif owner in ("np", "numpy"):
                return value.attr
        return None

    def _classify_numpy_call(
        self, call: ast.Call, attr: str
    ) -> Optional[TypeInfo]:
        """Type numpy array constructors *soundly*.

        The chosen Cython memoryview type must match the runtime buffer format
        exactly, otherwise numpy raises ``ValueError: Buffer dtype mismatch``
        at module import/timing.  Matching rules:

          * explicit ``dtype=`` (``np.float32``, ``int32``, ``float``, ...) --
            typed only when the format is a known Cython scalar
            (``float``/``double``/32-bit ``int``); everything else
            (``int64``, ``bool``, ``uint8``, a bare ``int``, ...) stays
            un-annotated;
          * ``zeros/ones/empty/full/linspace`` -- float64 by default -> double;
          * ``arange`` -- float64 only when an argument is a float literal
            (the default int64 dtype cannot be addressed as ``long`` on a
            Windows/MSVC ``long`` is 32-bit);
          * ``array`` -- element constants reveal the dtype: all-float list ->
            double, otherwise the default int64 and stays un-annotated.
        """
        if attr not in ("zeros", "ones", "empty", "full", "array", "arange", "linspace"):
            return None
        ndim = self._ndim_from_call(call, attr)

        dtype = None
        explicit = None
        for kw in call.keywords:
            if kw.arg == "dtype":
                explicit = self._dtype_name_from_kw(kw.value)
                break
        if explicit is None and len(call.args) >= 2 and attr in (
            "zeros", "ones", "empty", "full", "array",
        ):
            # ``np.zeros(3, np.int32)`` passes the dtype positionally.
            explicit = self._dtype_name_from_kw(call.args[1])
        if explicit is not None:
            dtype = _DTYPE_TO_CYTHON.get(explicit)
        elif attr in ("zeros", "ones", "empty", "full", "linspace"):
            dtype = "double"
        elif attr == "arange":
            if any(
                isinstance(a, ast.Constant) and isinstance(a.value, float)
                for a in call.args
            ):
                dtype = "double"
        else:  # attr == "array"
            arg = call.args[0] if call.args else None
            if (
                isinstance(arg, (ast.List, ast.Tuple))
                and arg.elts
                and all(
                    isinstance(e, ast.Constant) and isinstance(e.value, float)
                    for e in arg.elts
                )
            ):
                dtype = "double"

        if dtype is None:
            return None
        if ndim == 1:
            return TypeInfo(f"{dtype}[:]", f"numpy 1-D array via np.{attr}")
        if ndim == 2:
            return TypeInfo(f"{dtype}[:, :]", f"numpy 2-D array via np.{attr}")
        return None

    def _ndim_from_call(self, call: ast.Call, attr: str) -> int:
        args = call.args
        if not args:
            return 1
        if attr == "array":
            arg = args[0]
            if isinstance(arg, (ast.List, ast.Tuple)):
                if arg.elts and isinstance(arg.elts[0], (ast.List, ast.Tuple)):
                    return 2
                return 1
            return 1
        shape = args[0]
        if isinstance(shape, ast.Constant):
            return 1  # scalar -> 1-D
        if isinstance(shape, (ast.Tuple, ast.List)):
            return len(shape.elts)
        if isinstance(shape, ast.Name):
            return 1  # conservative default
        return 1

    def _classify_sequence(self, node: ast.AST) -> Optional[TypeInfo]:
        elts = getattr(node, "elts", [])
        if not elts:
            return None
        first = elts[0]
        if all(
            isinstance(e, ast.Constant)
            and type(getattr(e, "value", None))
            == type(getattr(first, "value", None))
            for e in elts
        ):
            pytype = type(first.value)  # type: ignore[attr-defined]
            if pytype in (int, float):
                kind = "list" if isinstance(node, ast.List) else "tuple"
                return TypeInfo(kind, f"{kind} of {pytype.__name__}")
        return None

    def _cython_from_annotation(self, ann: ast.AST) -> Optional[str]:
        if isinstance(ann, ast.Name):
            return {
                "int": "int",
                "float": "double",
                "double": "double",
                "str": "str",
                "bytes": "bytes",
                "bool": "bint",
            }.get(ann.id)
        if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
            return {
                "int": "int",
                "float": "double",
                "double": "double",
                "str": "str",
            }.get(ann.value)
        return None


# ------------------------------------------------------------------
# Standalone helpers
# ------------------------------------------------------------------

def _is_range_call(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "range"
    )


# ==================================================================
# _ClassAnalyzer — instance-attribute inference + cdef-class eligibility
# ==================================================================

class _ClassAnalyzer(ast.NodeVisitor):
    """Collect typed ``self.<attr>`` writes across a class's methods.

    Determines whether the class is a candidate for emission as a Cython
    ``cdef class``.  A class is eligible only when:

      * it has no base classes and no decorators;
      * its body contains methods (and ``pass``) only;
      * every ``self.<attr> = ...`` assignment has a statically known type and
        there are no conflicting types for the same attribute.

    Otherwise the generator falls back to a plain ``class``.
    """

    def __init__(self, owner: TypeInferencer) -> None:
        self.owner = owner
        self.cls_name = ""
        self.attrs: Dict[str, str] = {}
        self.attr_reasons: Dict[str, str] = {}
        self.eligible = True
        self.reason = ""
        self._method_scope: Optional[str] = None
        #: every ``self.<attr>`` name that is written somewhere in a method.
        self.written_attrs: Set[str] = set()

    def analyze(self, node: ast.ClassDef) -> ClassInfo:
        self.cls_name = node.name
        self.attrs = {}
        self.attr_reasons = {}
        self.eligible = True
        self.reason = ""
        self.written_attrs = set()

        if node.bases:
            self._ineligible("has base classes")
        if node.decorator_list:
            self._ineligible("has decorators")

        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self._method_scope = stmt.name
                for inner in ast.walk(stmt):
                    if isinstance(inner, ast.Pass):
                        continue
                    if isinstance(inner, ast.Assign):
                        self._visit_assign(inner)
                    elif isinstance(inner, ast.AugAssign):
                        self._visit_aug_assign(inner)
                    elif isinstance(inner, ast.AnnAssign):
                        self._visit_ann_assign(inner)
            elif isinstance(stmt, (ast.Pass,)):
                continue
            else:
                self._ineligible("non-method class-body statement")

        # Any attribute that is written but never got a concrete type means we
        # cannot declare it in a cdef class -> fall back to a plain class.
        untyped = self.written_attrs - set(self.attrs)
        if untyped:
            self._ineligible(
                "attribute(s) without a statically known type: "
                + ", ".join(sorted(untyped))
            )

        reason = self.reason or "all instance attributes are statically typed"

        return ClassInfo(
            name=self.cls_name,
            attrs=dict(self.attrs),
            attr_reasons=dict(self.attr_reasons),
            eligible=self.eligible,
            reason=reason,
        )

    def _ineligible(self, why: str) -> None:
        if self.eligible:
            self.reason = f"not a cdef class: {why}"
        self.eligible = False

    def _is_self_attr(self, target: ast.AST) -> Optional[str]:
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            if target.value.id == "self":
                return target.attr
        return None

    def _record(self, attr: str, info: "Optional[TypeInfo]") -> None:
        self.written_attrs.add(attr)
        if info is None or not info.cython_type:
            return  # untyped for now; handled at the end of analyze()
        ctype = info.cython_type
        if attr in self.attrs:
            if self.attrs[attr] != ctype:
                self._ineligible(
                    f"attribute 'self.{attr}' has conflicting types "
                    f"({self.attrs[attr]} vs {ctype})"
                )
            return
        self.attrs[attr] = ctype
        self.attr_reasons[attr] = info.reason

    def _visit_assign(self, node: ast.Assign) -> None:
        # Only single-target, single-name writes, e.g. self.x = <value>.
        if len(node.targets) != 1:
            self._ineligible("multiple assignment targets in a method")
            return
        attr = self._is_self_attr(node.targets[0])
        if attr:
            info = self.owner._classify_value(node.value, self._method_scope)
            self._record(attr, info)
        elif isinstance(node.targets[0], ast.Name):
            # plain local write inside a method - fine (not an attribute).
            pass
        else:
            self._ineligible(f"unsupported assignment target in method '{self._method_scope}'")

    def _visit_aug_assign(self, node: ast.AugAssign) -> None:
        attr = self._is_self_attr(node.target)
        if attr:
            info = self.owner._classify_value(node.value, self._method_scope)
            # AugAssign promotes to the operand type; reuse the classify but
            # only accept concrete numeric/str types.
            self._record(attr, info)

    def _visit_ann_assign(self, node: ast.AnnAssign) -> None:
        attr = self._is_self_attr(node.target) if isinstance(node.target, ast.Attribute) else None
        if attr:
            self.written_attrs.add(attr)
            cytype = self.owner._cython_from_annotation(node.annotation)
            if cytype:
                self.attrs[attr] = cytype
                self.attr_reasons[attr] = f"explicit annotation '{ast.unparse(node.annotation)}'"
            else:
                self._ineligible(
                    f"attribute 'self.{attr}' has an unsupported annotation "
                    f"'{ast.unparse(node.annotation)}'"
                )


# ==================================================================
# _FunctionAnalyzer — per-function arg / return type inference
# ==================================================================

class _FunctionAnalyzer(ast.NodeVisitor):
    """Analyse the body of a single function to infer argument and return types.

    The heuristic for arguments:
        * Walk all uses of each argument inside the function body.
        * If every use is in an arithmetic context (BinOp with int/float
          operands) the argument type is ``double``.
        * If every use is in a string context the argument type is ``str``.
        * Otherwise the argument type is left unknown.

    Return types are inferred from the ``Value``s of ``Return`` statements.
    """

    _ARITH_NODE = (ast.BinOp, ast.AugAssign, ast.NamedExpr)

    def __init__(self, owner: TypeInferencer) -> None:
        self.owner = owner
        self.fn_info: Optional[FunctionInfo] = None

    def classify_args(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        parent_scope: str,
        qual: str,
    ) -> FunctionInfo:
        info = self.owner.functions[parent_scope][qual]
        self.fn_info = info

        # Classify arguments and make them visible in the function scope.
        arg_nodes = list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs)
        arg_names = [a.arg for a in arg_nodes]
        for a, aname in zip(arg_nodes, arg_names):
            # An explicit annotation wins over the body-context heuristic
            # (e.g. `name: str` typed `str` even if the body is numeric-ish).
            cytype: Optional[str] = None
            why = ""
            annotated = a.annotation is not None
            if annotated:
                cytype = self.owner._cython_from_annotation(a.annotation)
                ann_text = ast.unparse(a.annotation)
                if cytype:
                    why = f"explicit annotation '{ann_text}'"
                # else: annotation exists but maps to no C type (Path, list, ...)
                # -> leave untyped (object) rather than guessing from the body.
            if cytype is None and not annotated:
                usage = self._arg_usage(node, aname)
                if usage:
                    cytype = usage
                    why = (
                        "argument used in "
                        f"{'numeric' if usage == 'double' else 'string'} context"
                    )
            if cytype:
                info.arg_types[aname] = cytype
                info.reasons.append(f"arg '{aname}' -> {cytype} ({why})")
                scope = self.owner.scopes.setdefault(
                    self.owner.current_scope, {}
                )
                scope[aname] = TypeInfo(
                    cython_type=cytype,
                    reason=why,
                    kind="arg",
                )
        return info

    def classify_return(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        parent_scope: str,
        qual: str,
    ) -> FunctionInfo:
        info = self.owner.functions[parent_scope][qual]
        ret_type = self._return_type(node)
        if ret_type:
            info.return_type = ret_type
            info.reasons.append(f"return -> {ret_type}")
        return info

    # ------------------------------------------------------------------
    # Argument usage analysis
    # ------------------------------------------------------------------
    def _arg_usage(
        self, func: ast.FunctionDef | ast.AsyncFunctionDef, argname: str
    ) -> Optional[str]:
        """Return 'double' or 'str' or None for an argument."""
        all_uses = _find_name_uses(func.body, argname)
        if not all_uses:
            return None  # argument never used; leave untyped
        is_numeric = all(self._is_numeric_ctx(u) for u in all_uses)
        is_string = all(self._is_string_ctx(u) for u in all_uses)
        if is_numeric:
            return "double"
        if is_string:
            return "str"
        return None

    def _is_numeric_ctx(self, use_ctx: ast.AST) -> bool:
        """True if *use_ctx* appears in a genuinely numeric context.

        For a BinOp/AugAssign we look at the *sibling* operand: if it is a
        number literal (or a known numeric expression) and the operator is an
        arithmetic one, the context is numeric.  A string concatenation such as
        ``"hi " + name`` must NOT be treated as numeric, even though its parent
        is a BinOp.
        """
        p = getattr(use_ctx, "_parent", None)
        if p is None:
            return False
        if isinstance(p, ast.BinOp):
            if not isinstance(
                p.op,
                (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow),
            ):
                return False
            other = p.right if p.left is use_ctx else p.left
            return self._binop_other_is_numeric(p, other)
        if isinstance(p, ast.AugAssign):
            if not isinstance(
                p.op,
                (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow),
            ):
                return False
            return isinstance(
                getattr(p.value, "value", None), (int, float)
            ) or not _is_str_like(p.value)
        # In a call like `int(x)`, `float(x)` — still numeric.
        if isinstance(p, ast.Call) and isinstance(p.func, ast.Name):
            if p.func.id in ("int", "float", "abs", "round"):
                return True
        return False

    def _binop_other_is_numeric(self, binop: ast.BinOp, other: ast.AST) -> bool:
        """Decide whether a BinOp operand *other* anchors a numeric context.

        The only case we must exclude is a string concatenation turn that
        would otherwise be a false-positive numeric context: when *other* is a
        string literal (``hello + name``).  Everything else (a number literal,
        another name, a nested expression) is treated as numeric.
        """
        if _is_str_like(other):
            return False
        return True

    def _looks_numeric(self, node: ast.AST) -> bool:
        """Roughly guess whether *node* is a numeric expression."""
        if isinstance(node, ast.Constant):
            return isinstance(node.value, (int, float)) and not isinstance(
                node.value, bool
            )
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return self._looks_numeric(node.operand)
        if isinstance(node, ast.BinOp):
            return self._looks_numeric(node.left) or self._looks_numeric(node.right)
        # A Name whose type is already known to be numeric counts too.
        if isinstance(node, ast.Name):
            ti = self.owner.scopes.get(self.owner.current_scope, {}).get(node.id)
            if ti and ti.cython_type in ("int", "double", "float", "bint"):
                return True
        return False

    def _is_string_ctx(self, use_ctx: ast.AST) -> bool:
        p = getattr(use_ctx, "_parent", None)
        if p is None:
            return False
        if isinstance(p, ast.BinOp) and isinstance(p.op, ast.Add):
            other = p.right if p.left is use_ctx else p.left
            return _is_str_like(other)
        if isinstance(p, ast.Call):
            func = p.func
            # str(x) -> clearly a string context.
            if isinstance(func, ast.Name) and func.id == "str":
                return True
            # "sep".join(x), x.upper(), x.format(...) etc.
            if isinstance(func, ast.Attribute) and func.attr in (
                "join",
                "upper",
                "lower",
                "strip",
                "format",
                "replace",
                "startswith",
                "endswith",
                "split",
            ):
                return True
            return False
        return False

    # ------------------------------------------------------------------
    # Return type
    # ------------------------------------------------------------------
    def _return_type(
        self, func: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> Optional[str]:
        types: Set[str] = set()
        for node in _returns_in(func):
            t = self.owner._classify_value(node.value)
            if t and t.cython_type:
                types.add(t.cython_type)
        if len(types) == 1:
            return types.pop()
        if len(types) == 0:
            return None
        # multiple different types -> leave untyped
        return None


def _find_name_uses(body: list, name: str) -> list[ast.Name]:
    """Return all ``ast.Name(id=name)`` nodes inside *body*.

    Each returned node carries an ``_parent`` attribute pointing at the AST
    node that directly holds it, which is used for context classification.
    Inner function definitions are not crossed (they are separate scopes).
    """
    uses: list[ast.Name] = []

    def walk(node: ast.AST, parent: ast.AST) -> None:
        if isinstance(node, ast.FunctionDef) or isinstance(node, ast.AsyncFunctionDef):
            return  # do not descend into nested function scopes
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Name) and child.id == name:
                child._parent = node  # type: ignore[attr-defined]
                uses.append(child)
                walk(child, node)
            else:
                walk(child, node)

    for stmt in body:
        walk(stmt, stmt)

    return uses
