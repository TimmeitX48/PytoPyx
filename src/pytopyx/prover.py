"""AST pass 1: *proven* static types for the Cython backend.

The rule of this module is simple: a name gets a C type only when every value
it can ever hold is known to survive the round trip through that C type.
Anything else stays an ordinary Python object, so the compiled module returns
exactly what CPython returns.

What can be proven
------------------
``double``
    a local whose every binding is a ``float`` expression.
``Py_ssize_t``
    the counter of ``for i in range(...)`` that is only read inside the loop.
    (Arithmetic on it that could leave 64 bits is done on Python ints by the
    generator, see :class:`pytopyx.boxing.Boxer`.)
``str`` / ``list`` / ``dict`` / ``set``
    a local that is only ever bound to displays/literals of that exact type.

With ``trust_annotations=True`` (single-module builds) the programmer's
``float`` annotations are taken as a contract as well.  That unlocks ``double``
arguments, ``cpdef`` functions, ``cdef class`` attributes and typed numpy
``float64`` buffers.  Whole applications (``embed``) are translated with
``trust_annotations=False``, because ordinary programs annotate loosely
(``amount: float`` that is really given an ``int``).

Python ints do not overflow, C ints do.  So an int is typed only if it is a loop
counter or if its bounds are known and fit into 64 bits.

A counter that is mostly combined with Python objects stays an object as well:
converting it at every use costs more than the typed loop saves.

Arguments have no known type, so a function that calculates with them gets a
second body (:class:`_Specializer`).  It runs when the arguments turn out to be
exact floats or small ints; any other call takes the ordinary body.  Functions
that calculate with numpy arrays, ``bytes`` or lists of floats get another one,
see :mod:`pytopyx.arrays` and :mod:`pytopyx.sequences`.
"""

from __future__ import annotations

import ast
from typing import Dict, Iterator, List, Optional, Set, Tuple

from .libm import FUNCTIONS, MAX_EXPONENT
from .models import ClassInfo, FunctionInfo, TypeInfo

# C names Cython parses as *types* in parameter position.  A bare untyped
# parameter whose identifier matches one of these (``def f(char)``) is read as
# ``char`` the type followed by a missing declarator, so Cython reports
# "Empty declarator".  Prefixing ``object`` inside the signature keeps the
# identifier a plain Python parameter name while preserving the callable's
# keyword-argument name (``f(char=...)``).
_CYTHON_TYPE_KEYWORDS: frozenset = frozenset(
    "auto array bint char complex const double enum extern float gil int long "
    "nogil object register short signed sizeof size_t static struct suffix "
    "thread unsigned void volatile Py_ssize_t Py_ssize Py_UCS4 wchar_t "
    "ptrdiff_t intptr_t uintptr_t".split()
)

FuncNode = (ast.FunctionDef, ast.AsyncFunctionDef)
_Comprehension = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)

INT64 = 2**63 - 1
#: a loop that counts one by one cannot get further than this in practice
#: (2**48 iterations take days even at one per nanosecond).
MAX_ITERATIONS = 2**48
#: upper bound of ``len()``: a Py_ssize_t, kept one bit below the limit.
MAX_LEN = 2**62

#: ints below this limit convert to double exactly.
MAX_EXACT = 2**53 - 1

#: with factors below this limit ``i * width + j`` fits into 64 bits.
SMALL = 2**31 - 1

#: tests of an argument, see ``FastBody.checks``.
CHECKS = {
    "float": "type({0}) is float",
    "int": f"type({{0}}) is int and {-MAX_EXACT} <= {{0}} <= {MAX_EXACT}",
}
CHECKS["small"] = f"type({{0}}) is int and {-SMALL} <= {{0}} <= {SMALL}"
CHECKS["str"] = "type({0}) is str"
CHECKS["bytes"] = "type({0}) is bytes"
CHECKS["floats"] = "type({0}) is list and (not {0} or type({0}[0]) is float)"
CHECKS["number"] = f"(type({{0}}) is float or {CHECKS['int']})"

UNKNOWN = "?"
_CTYPE = {
    "float": "double",
    "index": "Py_ssize_t",
    "long": "Py_ssize_t",
    "char": "Py_UCS4",
    "str": "str",
    "list": "list",
    "dict": "dict",
    "set": "set",
    "bytes": "bytes",
    "floats": "list",
    "mv1": "double[:]",
    "mv2": "double[:, :]",
}
_REASON = {
    "float": "every assigned value is a float",
    "index": "counter of a range() loop",
    "long": "every assigned value is an int that fits into 64 bits",
    "char": "every assigned value is one character",
    "str": "every assigned value is a str",
    "list": "every assigned value is a list",
    "dict": "every assigned value is a dict",
    "set": "every assigned value is a set",
    "bytes": "bytes, only its items are used",
    "floats": "list of floats, only its items are used",
    "mv1": "1-D float64 array, only indexed",
    "mv2": "2-D float64 array, only indexed",
}
_NUM = ("float", "int", "index", "bool")
_BIT_OPS = (ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift)
#: kinds whose items are numbers, see :mod:`pytopyx.sequences`.
_ITEMS = {"bytes": "int", "floats": "float"}
_TEXT = ("str", "char")

# math functions that always return a Python float.
_MATH_FLOAT = frozenset(
    "sqrt sin cos tan asin acos atan atan2 sinh cosh tanh asinh acosh atanh "
    "exp exp2 expm1 log log2 log10 log1p pow fabs hypot radians degrees "
    "copysign fmod dist fsum erf erfc gamma lgamma cbrt".split()
)
_MATH_CONST = frozenset({"pi", "e", "tau", "inf", "nan"})

_STR_METHODS = {
    **{m: "str" for m in (
        "upper lower strip lstrip rstrip capitalize title swapcase casefold "
        "center ljust rjust zfill replace format join removeprefix "
        "removesuffix expandtabs translate").split()},
    **{m: "bool" for m in (
        "startswith endswith isalnum isalpha isascii isdecimal isdigit "
        "isidentifier islower isnumeric isprintable isspace istitle isupper"
    ).split()},
    **{m: "list" for m in "split rsplit splitlines".split()},
    **{m: "int" for m in "find rfind index rindex count".split()},
}

#: methods of a string that C calculates for a single character.
CHAR_METHODS = frozenset(
    "isalpha isdigit isalnum isspace isdecimal isnumeric islower isupper".split())
_ORDER = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)

#: functions that look at (or rewrite) the local namespace by name.
_NAMESPACE_CALLS = frozenset({"locals", "vars", "eval", "exec", "dir"})
#: dunder methods that behave identically on a ``cdef class``.
_CDEF_DUNDERS = frozenset(
    "__init__ __repr__ __str__ __len__ __call__ __bool__ __iter__ "
    "__contains__ __getitem__".split()
)


def is_range_call(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "range"
        and 1 <= len(node.args) <= 3
        and not node.keywords
        and not any(isinstance(a, ast.Starred) for a in node.args)
    )


def const_int(node: Optional[ast.AST]) -> Optional[int]:
    """Value of an int literal (with an optional sign), else None."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        inner = const_int(node.operand)
        if inner is None:
            return None
        return -inner if isinstance(node.op, ast.USub) else inner
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _constant_kind(node: Optional[ast.AST]) -> Optional[str]:
    value = const_int(node)
    if value is not None:
        return "index" if abs(value) <= MAX_EXACT else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    is_float = isinstance(node, ast.Constant) and type(node.value) is float
    return "float" if is_float else None


def is_char_literal(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant) and type(node.value) is str
        and len(node.value) == 1
    )


def char_compare(node: ast.AST, is_char, is_text) -> bool:
    """Does C compare the characters in *node* like Python the strings?

    *is_char* tells a C character, *is_text* a variable of the C type str."""
    if not isinstance(node, ast.Compare):
        return False
    parts = [node.left, *node.comparators]
    if all(isinstance(op, _ORDER) for op in node.ops):
        return any(map(is_char, parts)) and all(
            is_char(x) or is_char_literal(x) for x in parts)
    if len(node.ops) != 1 or not isinstance(node.ops[0], (ast.In, ast.NotIn)):
        return False
    where = parts[1]
    return is_char(parts[0]) and (
        is_text(where)
        or isinstance(where, ast.Constant) and type(where.value) is str
        or isinstance(where, (ast.Tuple, ast.List, ast.Set)) and bool(where.elts)
        and all(map(is_char_literal, where.elts))
    )


class _Item(ast.expr):
    """What a loop over *value* assigns to its variable."""

    _fields = ("value",)


class _Count(ast.expr):
    """The number ``enumerate(value)`` counts."""

    _fields = ("value",)


def _power_of_two(*numbers: int) -> int:
    """The smallest power *p* of 2 with ``-p <= n < p`` for all *numbers*."""
    return 1 << max((n if n >= 0 else ~n).bit_length() for n in numbers)


def combine(a, op: ast.operator, b) -> Optional[Tuple[int, int]]:
    """Bounds of ``a op b`` for ints within the bounds *a* and *b*, None if
    the result may leave 64 bits."""
    if isinstance(op, ast.Add):
        out = a[0] + b[0], a[1] + b[1]
    elif isinstance(op, ast.Sub):
        out = a[0] - b[1], a[1] - b[0]
    elif isinstance(op, ast.Mult):
        p = [x * y for x in a for y in b]
        out = min(p), max(p)
    elif isinstance(op, ast.FloorDiv) and b[0] > 0:
        out = min(a[0] // y for y in b), max(a[1] // y for y in b)
    elif isinstance(op, ast.FloorDiv):
        m = max(map(abs, a))
        out = 0 if a[0] >= 0 and b[0] >= 0 else -m, m
    elif isinstance(op, ast.Mod):
        # The sign is that of the divisor.
        out = min(b[0] + 1, 0), max(b[1] - 1, 0)
    elif isinstance(op, ast.BitAnd):
        tops = [x[1] for x in (a, b) if x[0] >= 0]
        out = (0, min(tops)) if tops else (-_power_of_two(a[0], b[0]), max(a[1], b[1]))
    elif isinstance(op, (ast.BitOr, ast.BitXor)):
        p = _power_of_two(*a, *b)
        out = 0 if a[0] >= 0 and b[0] >= 0 else -p, p - 1
    elif isinstance(op, ast.LShift) and a[0] >= 0 and 0 <= b[0] and b[1] < 63:
        out = a[0] << b[0], a[1] << b[1]
    elif isinstance(op, ast.RShift) and 0 <= b[0] and b[1] < 64:
        out = min(a[0] >> y for y in b), max(a[1] >> y for y in b)
    else:
        return None
    return out if -INT64 <= out[0] and out[1] <= INT64 else None


def hull(parts) -> Optional[Tuple[int, int]]:
    """Bounds of an int that is one of several."""
    if not all(parts):
        return None
    return min(p[0] for p in parts), max(p[1] for p in parts)


def call_bounds(node: ast.Call, bounds_of, length) -> Optional[Tuple[int, int]]:
    """Bounds of what a builtin returns if that is an int."""
    name, args = node.func.id, node.args
    if name == "len" and len(args) == 1:
        return 0, length(args[0])
    if name == "ord":
        return 0, 0x10FFFF
    if name not in ("min", "max", "abs") or (name == "abs") != (len(args) == 1):
        return None
    parts = [bounds_of(a) for a in args]
    out = hull(parts)
    if out is None:
        return None
    if name == "abs":
        return 0 if out[0] <= 0 <= out[1] else min(map(abs, out)), max(map(abs, out))
    pick = min if name == "min" else max
    return pick(p[0] for p in parts), pick(p[1] for p in parts)


def _args_of(func: ast.AST) -> List[ast.arg]:
    a = func.args
    out = [*a.posonlyargs, *a.args, *a.kwonlyargs]
    if a.vararg:
        out.append(a.vararg)
    if a.kwarg:
        out.append(a.kwarg)
    return out


def _all_names(node: ast.AST) -> Set[str]:
    """Every identifier mentioned anywhere below *node* (over-approximation)."""
    out: Set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            out.update(n.names)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
    return out


def pairs_of(node: ast.Assign) -> Optional[List[Tuple[ast.expr, ast.expr]]]:
    """``a, b = x, y`` as pairs, None for any other assignment."""
    if len(node.targets) != 1:
        return None
    t, v = node.targets[0], node.value
    if (
        isinstance(t, (ast.Tuple, ast.List)) and isinstance(v, (ast.Tuple, ast.List))
        and len(t.elts) == len(v.elts)
        and not any(isinstance(e, ast.Starred) for e in (*t.elts, *v.elts))
    ):
        return list(zip(t.elts, v.elts))
    return None


def child_nodes(node: ast.AST) -> List[ast.AST]:
    """``ast.iter_child_nodes`` as a list, which is faster."""
    out: List[ast.AST] = []
    for field in node._fields:
        value = getattr(node, field, None)
        if isinstance(value, ast.AST):
            out.append(value)
        elif isinstance(value, list):
            out += [v for v in value if isinstance(v, ast.AST)]
    return out


def copy_tree(node):
    """A deep copy of a syntax tree.  What earlier passes attached to the nodes
    is shared, not copied, and so are ``Load()`` and the operators."""
    if isinstance(node, list):
        return [copy_tree(n) for n in node]
    if not isinstance(node, ast.AST) or not node._fields:
        return node
    new = node.__class__.__new__(node.__class__)
    attributes = new.__dict__
    attributes.update(node.__dict__)
    for field in node._fields:
        value = attributes.get(field)
        if isinstance(value, (ast.AST, list)):
            attributes[field] = copy_tree(value)
    return new


def own_nodes(
    stmts: List[ast.stmt], captured: Set[str]
) -> Iterator[Tuple[ast.AST, Optional[ast.AST]]]:
    """Yield ``(node, parent)`` for the nodes that run in this very scope.

    Bodies of nested functions, lambdas, classes and comprehensions are not
    entered; the names they mention are collected into *captured* instead.
    """
    stack: List[Tuple[ast.AST, Optional[ast.AST]]] = [
        (s, None) for s in reversed(stmts)
    ]
    while stack:
        node, parent = stack.pop()
        yield node, parent
        if isinstance(node, _Comprehension):
            captured.update(_all_names(node))
            continue
        if isinstance(node, (*FuncNode, ast.Lambda)):
            inner = node.body if isinstance(node.body, list) else [node.body]
            for part in (*inner, *_args_of(node), *getattr(node, "type_params", ())):
                captured.update(_all_names(part))
            children = [*node.args.defaults, *(d for d in node.args.kw_defaults if d)]
            children += getattr(node, "decorator_list", [])
        elif isinstance(node, ast.ClassDef):
            for part in (*node.body, *getattr(node, "type_params", ())):
                captured.update(_all_names(part))
            children = [
                *node.bases, *(k.value for k in node.keywords), *node.decorator_list
            ]
        else:
            children = child_nodes(node)
        children.reverse()
        stack += [(c, node) for c in children]


# ----------------------------------------------------------------------
# Definite assignment
# ----------------------------------------------------------------------

class _Flow:
    """Finds names that may be read before they are bound.

    A C variable always holds *something*, so such a read would silently
    produce ``0.0`` where Python raises ``UnboundLocalError``.
    ``run`` returns the set of names bound on every path that reaches the end
    of the statement list, or ``None`` when the end is unreachable.
    """

    def __init__(self, names: Set[str]) -> None:
        self.names = names
        self.bad: Set[str] = set()

    def _expr(self, node: Optional[ast.AST], have: Set[str]) -> None:
        if node is None:
            return
        for n, _ in own_nodes([node], set()):  # type: ignore[list-item]
            if (
                isinstance(n, ast.Name)
                and isinstance(n.ctx, ast.Load)
                and n.id in self.names
                and n.id not in have
            ):
                self.bad.add(n.id)

    def _stores(self, node: ast.AST) -> Set[str]:
        return {
            n.id
            for n, _ in own_nodes([node], set())  # type: ignore[list-item]
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }

    @staticmethod
    def _join(a: Optional[Set[str]], b: Optional[Set[str]]) -> Optional[Set[str]]:
        if a is None:
            return b
        if b is None:
            return a
        return a & b

    @staticmethod
    def _breaks(body: List[ast.stmt]) -> bool:
        todo: List[ast.AST] = list(body)
        while todo:
            n = todo.pop()
            if isinstance(n, ast.Break):
                return True
            if isinstance(n, (*FuncNode, ast.ClassDef)):
                continue
            if isinstance(n, (ast.For, ast.AsyncFor, ast.While)):
                todo.extend(n.orelse)
                continue
            todo.extend(c for c in ast.iter_child_nodes(n))
        return False

    def run(self, stmts: List[ast.stmt], have: Set[str]) -> Optional[Set[str]]:
        cur: Optional[Set[str]] = set(have)
        for stmt in stmts:
            if cur is None:
                cur = set(self.names)  # unreachable code: anything goes
                self._stmt(stmt, cur)
                cur = None
                continue
            cur = self._stmt(stmt, cur)
        return cur

    def _stmt(self, s: ast.stmt, have: Set[str]) -> Optional[Set[str]]:
        if isinstance(s, (ast.Return, ast.Raise)):
            for child in ast.iter_child_nodes(s):
                self._expr(child, have)
            return None
        if isinstance(s, (ast.Break, ast.Continue)):
            return None
        if isinstance(s, ast.AugAssign):
            if isinstance(s.target, ast.Name) and s.target.id in self.names - have:
                self.bad.add(s.target.id)
            self._expr(s.target, have)
            self._expr(s.value, have)
            return have
        if isinstance(s, ast.AnnAssign):
            self._expr(s.value, have)
            self._expr(s.target, have)
            if s.value is None:
                return have
            return have | self._stores(s.target)
        if isinstance(s, ast.If):
            self._expr(s.test, have)
            return self._join(self.run(s.body, have), self.run(s.orelse, have))
        if isinstance(s, ast.While):
            self._expr(s.test, have)
            self.run(s.body, have)
            forever = isinstance(s.test, ast.Constant) and bool(s.test.value)
            if forever and not self._breaks(s.body):
                return None
            self.run(s.orelse, have)
            return have
        if isinstance(s, (ast.For, ast.AsyncFor)):
            self._expr(s.iter, have)
            self._expr(s.target, have)
            self.run(s.body, have | self._stores(s.target))
            self.run(s.orelse, have)
            return have
        if isinstance(s, (ast.With, ast.AsyncWith)):
            inner = set(have)
            for item in s.items:
                self._expr(item.context_expr, inner)
                if item.optional_vars is not None:
                    self._expr(item.optional_vars, inner)
                    inner |= self._stores(item.optional_vars)
            self.run(s.body, inner)
            return have  # the context manager may swallow an exception
        if isinstance(s, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            out = self.run(s.body, have)
            if out is not None:
                out = self.run(s.orelse, out)
            for h in s.handlers:
                self._expr(h.type, have)
                out = self._join(out, self.run(h.body, have))
            if s.finalbody:
                fin = self.run(s.finalbody, have)
                if fin is None:
                    return None
                if out is not None:
                    out = out | fin
            return out
        self._expr(s, have)
        return have | self._stores(s)


# ----------------------------------------------------------------------
# Per-function facts
# ----------------------------------------------------------------------

class FunctionFacts:
    """Proven types of one function scope (attached to the AST node)."""

    def __init__(self, node: ast.AST, qual: str) -> None:
        self.node = node
        self.qual = qual
        #: local name -> kind (see ``_CTYPE``), only names that get a C type.
        self.kinds: Dict[str, str] = {}
        #: typed parameters, a subset of ``kinds``.
        self.typed_args: Dict[str, str] = {}
        #: what is reported about each name of ``kinds``.
        self.infos: Dict[str, TypeInfo] = {}
        self.intervals: Dict[str, Tuple[int, int]] = {}
        #: ints that stay Python objects, having no known bounds.
        self.ints: Set[str] = set()
        #: upper bound of the dimensions of an array, if known.
        self.lengths: Dict[str, int] = {}
        #: names that do not mean the module-level/builtin one here.
        self.shadow: Set[str] = set()
        self.as_cpdef = False
        self.returns_float = False
        self.is_nested = False
        #: name of the instance argument when the class has typed attributes.
        self.self_name: Optional[str] = None
        self.self_attrs: Set[str] = set()
        #: a range() counter is left untyped because that is faster.
        self.object_counters = False
        #: these are the facts of a :class:`FastBody`.
        self.checked = False
        #: the second body of the function, for arguments of known types.
        self.fast: Optional["FastBody"] = None
        #: another one, for arguments that are numpy arrays.
        self.fast_arrays: List["FastBody"] = []
        #: another one, for arguments that are strings.
        self.fast_text: Optional["FastBody"] = None
        #: and for bytes and lists of floats.
        self.fast_bytes: Optional["FastBody"] = None
        self.fast_floats: Optional["FastBody"] = None

    @property
    def fast_bodies(self) -> List["FastBody"]:
        single = (self.fast_text, self.fast_bytes, self.fast_floats, self.fast)
        return [*self.fast_arrays, *(f for f in single if f is not None)]

    @property
    def all_bodies(self) -> List["FastBody"]:
        twins = [f.twin for f in self.fast_bodies if f.twin is not None]
        return [*self.fast_bodies, *twins]


class FastBody:
    """A copy of a function's body that runs if its arguments pass a check."""

    def __init__(self, node: ast.AST, facts: FunctionFacts) -> None:
        self.node = node
        self.facts = facts
        #: argument -> (C variable, a key of ``CHECKS`` or the test)
        self.checks: Dict[str, Tuple[str, str]] = {}
        #: C variables that the ordinary body does not have -> source name
        self.renamed: Dict[str, str] = {}
        self.falls_through = True
        #: C ints of :mod:`pytopyx.arrays`.
        self.tags: List[str] = []
        #: the same without index checks, if *conditions* hold on entry,
        #: see :mod:`pytopyx.dense`.
        self.twin: Optional["FastBody"] = None
        #: it uses float32 or int32 arrays.
        self.narrow = False
        #: it changes nothing but its own variables and may give up half way.
        self.restarts = False
        self.conditions: List[str] = []


class ProvenTypes:
    """Proven types of a whole module."""

    def __init__(
        self,
        *,
        trust_annotations: bool = True,
        cross_module: bool = True,
        cdef_classes: bool = True,
    ) -> None:
        self.trust = trust_annotations
        self.cdef_classes = cdef_classes
        self.cross_module = cross_module and trust_annotations
        self.resolver = None
        self.scopes: Dict[str, Dict[str, TypeInfo]] = {"<module>": {}}
        self.functions: Dict[str, Dict[str, FunctionInfo]] = {"<module>": {}}
        self.classes: Dict[str, ClassInfo] = {}
        self.module_names: Dict[str, int] = {}
        self.star_import = False
        self.math_names: Set[str] = set()
        self.math_direct: Dict[str, str] = {}
        #: the module changes ``math`` itself.
        self.math_patched = False
        #: callable (possibly dotted) name -> True when it returns ``double``
        #: through a C-level call.
        self.c_functions: Dict[str, bool] = {}
        #: import statements that become ``cimport``: id(node) -> module names.
        self.cimports: Dict[int, List[str]] = {}
        self._facts: List[FunctionFacts] = []
        #: id of a function of the module -> its nodes, while it is analysed.
        self.scans: Dict[int, _Scan] = {}
        self.heapq_names: Set[str] = set()
        self.heapq_direct: Dict[str, str] = {}
        #: variables bound once, to a number -> "index" or "float".
        self.constants: Dict[str, str] = {}

    # -- public API -----------------------------------------------------
    def bind_resolver(self, resolver) -> "ProvenTypes":
        self.resolver = resolver
        return self

    def type_of(self, scope: str, name: str) -> Optional[TypeInfo]:
        return self.scopes.get(scope, {}).get(name)

    def function_of(self, scope: str, name: str) -> Optional[FunctionInfo]:
        return self.functions.get(scope, {}).get(name)

    def signatures(self) -> Dict[str, Tuple[Optional[str], Dict[str, str]]]:
        """C signatures other modules may ``cimport``: only what is really
        emitted as ``cpdef double f(double, ...)`` without defaults."""
        out = {}
        for f in self._facts:
            if f.as_cpdef and f.returns_float and not f.node.args.defaults:
                out[f.node.name] = ("double", {a: "double" for a in f.typed_args})
        return out

    def infer(self, tree: ast.Module) -> "ProvenTypes":
        self._scan_module(tree)
        self._classes_pass(tree)
        # A cpdef function returning double makes calls to it provably float,
        # which can type further locals; repeat until nothing changes.
        while True:
            before = dict(self.c_functions)
            self._facts = []
            self._walk(tree.body, "", None, set(), nested=False, top=True)
            for f in self._facts:
                if f.as_cpdef:
                    self.c_functions[f.node.name] = f.returns_float
            if self.c_functions == before:
                break
        from .arrays import ArraySpecializer
        from .sequences import BytesSpecializer, FloatsSpecializer
        from .strings import StringSpecializer

        for f in self._facts:
            f.fast = _Specializer(self, f).build()
            f.fast_arrays = ArraySpecializer(self, f).build()
            f.fast_text = StringSpecializer(self, f).build()
            f.fast_bytes = BytesSpecializer(self, f).build()
            f.fast_floats = FloatsSpecializer(self, f).build()
        self.scans.clear()  # the tree is going to be changed
        self._publish()
        return self

    # -- module level ---------------------------------------------------
    def _scan_module(self, tree: ast.Module) -> None:
        count = self.module_names

        def bind(name: str) -> None:
            count[name] = count.get(name, 0) + 1

        for node, _ in own_nodes(tree.body, set()):
            if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                bind(node.id)
            elif isinstance(node, (*FuncNode, ast.ClassDef)):
                bind(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names:
                    if a.name == "*":
                        self.star_import = True
                    else:
                        bind(a.asname or a.name.split(".")[0])
            elif isinstance(node, ast.ExceptHandler) and node.name:
                bind(node.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Global):
                for n in node.names:
                    bind(n)
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for a in stmt.names:
                    if a.name == "math" and count.get(a.asname or "math") == 1:
                        self.math_names.add(a.asname or "math")
                    if a.name == "heapq" and count.get(a.asname or "heapq") == 1:
                        self.heapq_names.add(a.asname or "heapq")
            elif isinstance(stmt, ast.ImportFrom) and stmt.module in ("math", "heapq"):
                direct = self.math_direct if stmt.module == "math" else self.heapq_direct
                for a in stmt.names:
                    if stmt.level == 0 and count.get(a.asname or a.name) == 1:
                        direct[a.asname or a.name] = a.name
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                kind = _constant_kind(stmt.value)
                for t in targets:
                    if kind and isinstance(t, ast.Name) and count.get(t.id) == 1:
                        self.constants[t.id] = kind
        self.math_patched = any(
            isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load)
            and isinstance(n.value, ast.Name) and n.value.id in self.math_names
            for n in ast.walk(tree)
        )
        if any(
            isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load)
            and isinstance(n.value, ast.Name) and n.value.id in self.heapq_names
            for n in ast.walk(tree)
        ):
            self.heapq_names.clear()
        if self.cross_module and self.resolver is not None:
            self._plan_cimports(tree)

    def math_function(self, call: ast.AST, shadow: Set[str]) -> Optional[str]:
        """Name of the ``math`` function *call* calls if C has the same."""
        if not isinstance(call, ast.Call) or call.keywords or self.math_patched:
            return None
        f, name = call.func, None
        if isinstance(f, ast.Name) and f.id not in shadow:
            name = self.math_direct.get(f.id)
        elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.value.id in self.math_names and f.value.id not in shadow:
                name = f.attr
        if FUNCTIONS.get(name or "") != len(call.args) or any(
            isinstance(a, ast.Starred) for a in call.args
        ):
            return None
        return name

    def _plan_cimports(self, tree: ast.Module) -> None:
        """Decide which imports of local modules can be static ``cimport``s.

        ``cimport m`` hides every plain Python attribute of ``m``, so it is
        only used when the module touches nothing but m's C functions.
        """
        for stmt in tree.body:
            if isinstance(stmt, ast.Import) and len(stmt.names) == 1:
                name = stmt.names[0].name
                if stmt.names[0].asname or not self.resolver.is_cimportable(name):
                    continue
                sigs = self.resolver.local_signatures(name)
                top = name.split(".")[0]
                used = {f"{name}.{fn}" for fn, s in sigs.items() if s[0]}
                if self.module_names.get(top) == 1 and self._only_uses(tree, top, used):
                    self.cimports[id(stmt)] = [name]
                    self.c_functions.update({u: True for u in used})
            elif isinstance(stmt, ast.ImportFrom) and not stmt.level and stmt.module:
                sigs = {
                    a.asname or a.name: self.resolver.local_function_signature(
                        a.asname or a.name, a.name
                    )
                    for a in stmt.names
                }
                if all(
                    s[0] and s[1] and self.module_names.get(n) == 1
                    for n, s in sigs.items()
                ):
                    self.cimports[id(stmt)] = [stmt.module]
                    self.c_functions.update({n: True for n in sigs})

    @staticmethod
    def _only_uses(tree: ast.AST, top: str, allowed: Set[str]) -> bool:
        """Is every mention of *top* a direct call of an *allowed* function?"""
        calls = 0
        for n in ast.walk(tree):
            if isinstance(n, ast.Call) and ast.unparse(n.func) in allowed:
                calls += 1
        total = sum(isinstance(n, ast.Name) and n.id == top for n in ast.walk(tree))
        return total == calls

    # -- classes ----------------------------------------------------------
    def _classes_pass(self, tree: ast.Module) -> None:
        subclassed: Set[str] = set()
        patched: Set[str] = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.ClassDef):
                subclassed.update(
                    b.id for b in n.bases if isinstance(b, ast.Name)
                )
            elif isinstance(n, ast.Attribute) and not isinstance(n.ctx, ast.Load):
                if isinstance(n.value, ast.Name):
                    patched.add(n.value.id)
        for n in ast.walk(tree):
            if not isinstance(n, ast.ClassDef):
                continue
            attrs, reason = self._class_attrs(n)
            if not reason and n not in tree.body:
                reason = "defined inside another scope"
            if not reason and self.module_names.get(n.name) != 1:
                reason = "its name is bound more than once"
            if not reason and (n.name in patched or n.name in subclassed):
                reason = "modified or subclassed in the module"
            info = ClassInfo(
                name=n.name,
                attrs=attrs if not reason else {},
                attr_reasons={a: "explicit annotation 'float'" for a in attrs},
                eligible=not reason,
                reason=f"not a cdef class: {reason}" if reason
                else "annotated float attributes",
            )
            n._ptp_class = info  # type: ignore[attr-defined]
            self.classes[n.name] = info

    def _class_attrs(self, cls: ast.ClassDef) -> Tuple[Dict[str, str], str]:
        """Attributes declared ``self.x: float = ...`` in ``__init__``."""
        if not self.trust or not self.cdef_classes:
            return {}, "cdef classes are disabled in this mode"
        if cls.bases or cls.keywords:
            return {}, "has base classes"
        if cls.decorator_list:
            return {}, "has decorators"
        if getattr(cls, "type_params", None):
            return {}, "is generic"
        attrs: Dict[str, str] = {}
        methods = []
        for i, stmt in enumerate(cls.body):
            if isinstance(stmt, FuncNode):
                if stmt.decorator_list:
                    return {}, "has decorated methods"
                if (
                    stmt.name.startswith("__")
                    and stmt.name.endswith("__")
                    and stmt.name not in _CDEF_DUNDERS
                ):
                    return {}, f"defines {stmt.name}"
                methods.append(stmt)
            elif not (
                isinstance(stmt, ast.Pass)
                or (i == 0 and isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Constant))
            ):
                return {}, "non-method class-body statement"
        for m in methods:
            if m.name != "__init__" or not m.args.args:
                continue
            me = m.args.args[0].arg
            for stmt in m.body:
                if (
                    isinstance(stmt, ast.AnnAssign)
                    and stmt.value is not None
                    and isinstance(stmt.target, ast.Attribute)
                    and isinstance(stmt.target.value, ast.Name)
                    and stmt.target.value.id == me
                    and self._is_float_annotation(stmt.annotation)
                ):
                    attrs[stmt.target.attr] = "double"
        if not attrs:
            return {}, "no attribute annotated as float in __init__"
        for m in methods:
            for n in ast.walk(m):
                target = value = None
                if isinstance(n, ast.Assign):
                    for t in n.targets:
                        if isinstance(t, ast.Attribute) and t.attr in attrs:
                            target, value = t, n.value
                elif isinstance(n, ast.AnnAssign):
                    target, value = n.target, n.value
                elif isinstance(n, ast.Delete):
                    for t in n.targets:
                        if isinstance(t, ast.Attribute):
                            attrs.pop(t.attr, None)
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(value, ast.Constant)
                    and type(value.value) not in (int, float)
                ):
                    attrs.pop(target.attr, None)
        if not attrs:
            return {}, "its float attributes also hold other values"
        return attrs, ""

    @staticmethod
    def _is_float_annotation(ann: Optional[ast.AST]) -> bool:
        return (isinstance(ann, ast.Name) and ann.id == "float") or (
            isinstance(ann, ast.Constant) and ann.value == "float"
        )

    # -- functions --------------------------------------------------------
    def _walk(self, stmts, prefix, cls, outer, *, nested: bool, top: bool) -> None:
        """Analyse every function below *stmts*.

        *outer* holds the locals of the enclosing functions.
        """
        for stmt in stmts:
            if isinstance(stmt, FuncNode):
                facts = self._function(
                    stmt, prefix + stmt.name, cls, outer, nested, top
                )
                stmt._ptp_facts = facts  # type: ignore[attr-defined]
                self._facts.append(facts)
                self._walk(
                    stmt.body, facts.qual + ".", None, facts.shadow,
                    nested=True, top=False,
                )
            elif isinstance(stmt, ast.ClassDef):
                self._walk(
                    stmt.body, f"{prefix}{stmt.name}.", stmt, outer,
                    nested=True, top=False,
                )
            else:
                for child in ast.iter_child_nodes(stmt):
                    if isinstance(child, (ast.stmt, ast.ExceptHandler)):
                        self._walk(
                            [child], prefix, cls, outer, nested=nested, top=False
                        )

    def _function(self, node, qual, cls, outer, nested, top) -> FunctionFacts:
        facts = FunctionFacts(node, qual)
        facts.shadow = set(outer)
        facts.is_nested = nested
        prover = _FunctionProver(self, facts, original=True)
        if cls is not None and node.args.args:
            info = cls._ptp_class
            if info.eligible:
                facts.self_name = node.args.args[0].arg
                facts.self_attrs = set(info.attrs)
        prover.prove()
        facts.as_cpdef = self._can_cpdef(node, facts, prover, top)
        return facts

    def _can_cpdef(self, node, facts, prover, top: bool) -> bool:
        a = node.args
        return bool(
            top
            and isinstance(node, ast.FunctionDef)
            and not node.decorator_list
            and not getattr(node, "type_params", None)
            and a.args
            and not (a.posonlyargs or a.kwonlyargs or a.vararg or a.kwarg)
            and len(facts.typed_args) == len(a.args)
            and self.module_names.get(node.name) == 1
            and not prover.is_generator
            and not prover.has_closure
        )

    def _publish(self) -> None:
        """Expose the result through the name-based lookup API."""
        for f in self._facts:
            parent, _, name = f.qual.rpartition(".")
            info = FunctionInfo(
                arg_types=dict(f.typed_args),
                return_type="double" if f.returns_float else None,
                is_nested=f.is_nested,
            )
            self.functions.setdefault(parent or "<module>", {})[name] = info
            f.infos = {
                n: TypeInfo(
                    _CTYPE[k],
                    "explicit annotation 'float'" if n in f.typed_args else _REASON[k],
                    kind="arg" if n in f.typed_args else "var",
                )
                for n, k in f.kinds.items()
            }
            self.scopes[f.qual] = f.infos
            for fast in f.all_bodies:
                cvars = {c for c, _ in fast.checks.values()}
                params = {a.arg for a in _args_of(f.node)}
                constants = {c for n, (c, _) in fast.checks.items() if n not in params}
                fast.facts.infos = {
                    n: TypeInfo(
                        _CTYPE[k],
                        "module variable, checked on entry" if n in constants
                        else "argument, checked on entry" if n in cvars else _REASON[k],
                        kind="var",
                    )
                    for n, k in fast.facts.kinds.items()
                }

    def is_builtin(self, name: str) -> bool:
        """Does a module-level lookup of *name* certainly find the builtin?"""
        return not (self.star_import or name in self.module_names)


class _Scan:
    """The nodes of a function, see :func:`own_nodes`."""

    def __init__(self, func: ast.AST) -> None:
        self.captured: Set[str] = set()
        self.nodes = list(own_nodes(func.body, self.captured))
        self.parent = {id(n): p for n, p in self.nodes}
        self.has_closure = any(
            isinstance(n, (*FuncNode, ast.Lambda, ast.GeneratorExp, ast.ClassDef))
            for n, _ in self.nodes
        )
        self.is_generator = any(
            isinstance(n, (ast.Yield, ast.YieldFrom)) for n, _ in self.nodes
        )


class _FunctionProver:
    """Computes the :class:`FunctionFacts` of a single function."""

    #: characters of strings are numbers in C, see :mod:`pytopyx.strings`.
    CHARS = True

    def __init__(
        self,
        owner: ProvenTypes,
        facts: FunctionFacts,
        checked: Optional[Dict[str, str]] = None,
        exact: Optional[Dict[str, str]] = None,
        original: bool = False,
    ) -> None:
        self.owner = owner
        self.facts = facts
        #: C copies of arguments whose type was checked: name -> kind.
        self.checked = checked or {}
        #: Python objects of a known type: name -> kind.
        self.exact = exact or {}
        #: range() counters that are better left as Python objects.
        self.object_counters: Set[str] = set()
        #: other ints that are better left as Python objects.
        self.object_ints: Set[str] = set()
        #: the same for characters.
        self.object_chars: Set[str] = set()
        #: local name -> bounds of the ints it can hold.
        self.bounds: Dict[str, Tuple[int, int]] = {}
        #: range() loops whose first value has known bounds.
        self.startable: Set[int] = set()
        #: checked int arguments are not further from zero than this.
        self.limit = MAX_EXACT
        #: is there an operator that keeps ints small?
        self._shrinking: Optional[bool] = None
        self.node = facts.node
        scan = owner.scans.get(id(self.node))
        if scan is None:
            scan = _Scan(self.node)
            if original:
                owner.scans[id(self.node)] = scan
        self.captured = scan.captured
        self.nodes = scan.nodes
        self.parent = scan.parent
        self.has_closure = scan.has_closure
        self.is_generator = scan.is_generator
        #: name -> list of value expressions; None marks an opaque binding.
        self.bindings: Dict[str, List[Optional[ast.AST]]] = {}
        self.range_args: Set[str] = set()
        self.env: Dict[str, Optional[str]] = {}

    # -- collection -------------------------------------------------------
    def _bind(self, name: str, value: Optional[ast.AST]) -> None:
        self.bindings.setdefault(name, []).append(value)

    def _collect(self) -> None:
        self.bindings = {}
        simple: Set[int] = set()
        for n, _ in self.nodes:
            if isinstance(n, ast.Assign):
                for t, v in [*((t, n.value) for t in n.targets), *(pairs_of(n) or ())]:
                    if isinstance(t, ast.Name):
                        simple.add(id(t))
                        self._bind(t.id, v)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                simple.add(id(n.target))
                if n.value is not None:
                    self._bind(n.target.id, n.value)
                else:
                    self.bindings.setdefault(n.target.id, [])
            elif isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name):
                simple.add(id(n.target))
                load = ast.Name(id=n.target.id, ctx=ast.Load())
                self._bind(n.target.id, ast.BinOp(load, n.op, n.value))
            elif isinstance(n, ast.NamedExpr):
                simple.add(id(n.target))
                self._bind(n.target.id, n.value)
            elif isinstance(n, ast.For) and isinstance(n.target, ast.Name):
                if is_range_call(n.iter):
                    simple.add(id(n.target))
                    self._bind(n.target.id, n)
                elif self.CHARS:
                    simple.add(id(n.target))
                    self._bind(n.target.id, _Item(n.iter))
            elif isinstance(n, ast.For) and self._enumerates(n):
                for t, value in zip(n.target.elts, (_Count, _Item)):
                    simple.add(id(t))
                    self._bind(t.id, value(n.iter.args[0]))
            elif isinstance(n, (*FuncNode, ast.ClassDef)):
                self._bind(n.name, None)
            elif isinstance(n, (ast.Import, ast.ImportFrom)):
                for a in n.names:
                    self._bind(a.asname or a.name.split(".")[0], None)
            elif isinstance(n, ast.ExceptHandler) and n.name:
                self._bind(n.name, None)
            elif isinstance(n, (ast.Global, ast.Nonlocal)):
                for name in n.names:
                    self._bind(name, None)
            if is_range_call(n):
                self.range_args.update(
                    a.id for a in n.args if isinstance(a, ast.Name)
                )
        for n, _ in self.nodes:
            if (
                isinstance(n, ast.Name)
                and not isinstance(n.ctx, ast.Load)
                and id(n) not in simple
            ):
                self._bind(n.id, None)

    def _enumerates(self, loop: ast.For) -> bool:
        """``for i, x in enumerate(text)``"""
        t, call = loop.target, loop.iter
        return (
            self.CHARS and isinstance(t, ast.Tuple) and len(t.elts) == 2
            and all(isinstance(x, ast.Name) for x in t.elts)
            and t.elts[0].id != t.elts[1].id
            and isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            and call.func.id == "enumerate" and self.owner.is_builtin("enumerate")
            and len(call.args) == 1 and not call.keywords
            and not isinstance(call.args[0], ast.Starred)
        )

    # -- driver -------------------------------------------------------------
    def prove(self) -> None:
        self._collect()
        facts = self.facts
        params = {a.arg for a in _args_of(self.node)}
        local = params | set(self.bindings)
        facts.shadow |= local
        if facts.self_name in self.bindings:
            facts.self_name = None

        # ``cdef double char`` would not parse, hence the keyword list.
        banned = self.captured | (local & _CYTHON_TYPE_KEYWORDS)
        for name, values in self.bindings.items():
            if any(v is None for v in values):
                banned.add(name)
        typed_params = (self._float_params() | set(self.checked)) - banned
        banned |= params - typed_params
        for n, _ in self.nodes:
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                if n.func.id in _NAMESPACE_CALLS:
                    banned |= local
            elif isinstance(n, ast.Compare) and any(
                isinstance(op, (ast.Is, ast.IsNot)) for op in n.ops
            ):
                # Identity of a number is lost in a C variable.
                banned.update(
                    x.id for x in (n.left, *n.comparators) if isinstance(x, ast.Name)
                    and self.checked.get(x.id) != "str"
                )

        # ``cdef list x`` means something else where ``list`` is a variable.
        ctypes = {
            k for k in _CTYPE
            if _CTYPE[k] not in ("str", "list", "dict", "set", "bytes") or self._builtin(_CTYPE[k])
        }
        while True:
            self._infer(banned, typed_params)
            typed = {n for n, k in self.env.items() if k in ctypes}
            flow = _Flow(typed)
            end = flow.run(self.node.body, typed & params)
            bad = flow.bad | {n for n in typed if not self._uses_ok(n)}
            ints = {n for n in bad if self.env[n] == "long"}
            if ints:  # still ints, but objects
                self.object_ints |= ints
                bad -= ints
                if not bad:
                    continue
            if not bad:
                slow = {
                    n for n in typed
                    if self.env[n] == "index" and n not in self.checked
                    and self._object_cost(n) > 0
                }
                ints = {
                    n for n in typed
                    if self.env[n] == "long"
                    and self._object_cost(n) + self._store_cost(n) >= 0
                }
                chars = {
                    n for n in typed
                    if self.env[n] == "char"
                    and self._object_cost(n) + self._char_store_cost(n) >= 0
                }
                if not slow and not ints and not chars:
                    break
                self.object_chars |= chars
                self.object_counters |= slow
                self.object_ints |= ints
                continue
            banned |= bad
            typed_params -= bad

        # Source order, so that the output is reproducible.
        facts.kinds = {n: k for n, k in self.env.items() if n in typed}
        facts.ints = {n for n, k in self.env.items() if k == "int"}
        facts.typed_args = {
            a.arg: "double" for a in _args_of(self.node) if a.arg in typed_params and a.arg in typed
        }
        self.falls_through = end is not None
        facts.object_counters = bool(self.object_counters)
        for name in typed:
            if self.env[name] in ("index", "long"):
                # A counter in C stays within 64 bits in any case.
                facts.intervals[name] = self.bounds.get(name, (-INT64, INT64))
        returns = [n for n, _ in self.nodes if isinstance(n, ast.Return)]
        facts.returns_float = bool(
            returns
            and end is None
            and not self.is_generator
            and isinstance(self.node, ast.FunctionDef)
            and all(r.value is not None and self.kind(r.value) == "float" for r in returns)
        )

    def _float_params(self) -> Set[str]:
        """Parameters the author declared as ``float`` (trusted mode only)."""
        if not self.owner.trust:
            return set()
        a = self.node.args
        positional = [*a.posonlyargs, *a.args]
        defaults = dict(
            zip([p.arg for p in positional[len(positional) - len(a.defaults):]], a.defaults)
        )
        defaults.update(
            {p.arg: d for p, d in zip(a.kwonlyargs, a.kw_defaults) if d is not None}
        )
        out = set()
        for p in [*positional, *a.kwonlyargs]:
            if not self.owner._is_float_annotation(p.annotation):
                continue
            d = defaults.get(p.arg)
            if d is None or const_int(d) is not None or self.kind(d) == "float":
                out.add(p.arg)
        return out

    def _infer(self, banned: Set[str], typed_params: Set[str]) -> None:
        """Kinds of all names, then the ints among them that fit into C."""
        self.startable = set()
        while True:
            self._solve(banned, typed_params)
            self.bounds = self._find_bounds()
            known = {
                id(v) for values in self.bindings.values() for v in values
                if isinstance(v, ast.For) and len(v.iter.args) >= 2
                and self.bounds_of(v.iter.args[0]) is not None
            }
            if known <= self.startable:
                break
            self.startable |= known
        for name, values in self.bindings.items():
            if (
                self.env[name] == "int" and name in self.bounds
                and name not in self.object_ints
                and not any(isinstance(v, ast.For) for v in values)
            ):
                self.env[name] = "long"

    def _solve(self, banned: Set[str], typed_params: Set[str]) -> None:
        """Least fixpoint of the kinds of all local names."""
        env = self.env = {n: None for n in self.bindings}
        for n in sorted(typed_params):
            kind = self.checked.get(n, "float")
            env[n] = "int" if kind == "long" else kind
        for n in banned:
            env[n] = UNKNOWN
        changed = True
        while changed:
            changed = False
            for name, values in self.bindings.items():
                if env[name] == UNKNOWN:
                    continue
                kind = env[name]
                for v in values:
                    k = self._range_kind(v) if isinstance(v, ast.For) else self.kind(v)
                    kind = self._join(kind, k)
                if kind == "char" and name in self.object_chars:
                    kind = "str"
                if kind != env[name]:
                    env[name] = kind
                    changed = True
        for name, kind in env.items():
            if kind is None:
                env[name] = UNKNOWN

    @staticmethod
    def _join(a: Optional[str], b: Optional[str]) -> Optional[str]:
        if a is None:
            return b
        if b is None or a == b:
            return a
        return "str" if {a, b} == {"char", "str"} else UNKNOWN

    # -- checks on how a typed name is used --------------------------------------
    def _loads(self, name: str) -> Iterator[ast.Name]:
        for n, _ in self.nodes:
            if isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load):
                yield n

    def _uses_ok(self, name: str) -> bool:
        kind = self.env[name]
        if kind == "index" and name not in self.checked:
            return all(self._inside_own_loop(u, name) for u in self._loads(name))
        if kind in ("mv1", "mv2"):
            return all(self._buffer_use_ok(u, kind) for u in self._loads(name))
        if kind in _ITEMS:
            return True
        if kind in _TEXT:  # Cython refuses to compile ``text[i] = x``
            return not any(
                isinstance(p, ast.Subscript) and p.value is u
                and not isinstance(p.ctx, ast.Load)
                for u in self._loads(name) for p in (self.parent.get(id(u)),)
            )
        return True

    def _object_cost(self, name: str) -> float:
        """Above zero if most uses of a counter need it as a Python object.
        A use inside an inner loop counts ten times as much, one that depends
        on a condition half as much."""
        return sum(
            -self._weight(use) if self.in_c(use) else self._weight(use)
            for use in self._loads(name)
        )

    def _store_cost(self, name: str) -> float:
        """The same for the assignments: an int calculated in C needs no
        object, one that is an object has to be converted."""
        cost = 0.0
        for n, _ in self.nodes:
            if isinstance(n, ast.AugAssign):
                stores = [(n.target, n.value)]
            elif isinstance(n, ast.Assign):
                stores = [*((t, n.value) for t in n.targets), *(pairs_of(n) or ())]
            else:
                continue
            for t, v in stores:
                if isinstance(t, ast.Name) and t.id == name:
                    if isinstance(n, ast.Assign) and const_int(v) is not None:
                        continue
                    cost += self._weight(n) * (-1 if self._is_c(v) else 0.5)
        return cost

    def _char_store_cost(self, name: str) -> float:
        """The same for a character: taking it out of a string needs no object."""
        cost = 0.0
        for n, _ in self.nodes:
            if isinstance(n, ast.For):
                if any(isinstance(t, ast.Name) and t.id == name for t in (
                        n.target, *getattr(n.target, "elts", ()))):
                    cost -= 10 * self._weight(n)
            elif isinstance(n, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in n.targets
            ):
                if not is_char_literal(n.value):
                    cost += self._weight(n) * (-1 if self.is_c_char(n.value) else 0.5)
        return cost

    def is_c_char(self, node: ast.AST) -> bool:
        """A character that is a number in the generated code."""
        if isinstance(node, ast.Name):
            return self.env.get(node.id) == "char"
        return (
            isinstance(node, ast.Subscript) and self._is_c_text(node.value)
            and self._is_c(node.slice) and self.kind(node) == "char"
        )

    def _is_c_text(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and self.env.get(node.id) == "str"

    def char_in_c(self, use: ast.AST) -> bool:
        """Is the character *use* used without making it a string?"""
        p = self.parent.get(id(use))
        if isinstance(p, ast.Attribute) and p.attr in CHAR_METHODS:
            call = self.parent.get(id(p))
            return isinstance(call, ast.Call) and call.func is p and not (
                call.args or call.keywords)
        if isinstance(p, ast.Call):
            return (
                isinstance(p.func, ast.Name) and p.func.id == "ord"
                and self._builtin("ord") and p.args == [use] and not p.keywords
            )
        if isinstance(p, ast.Assign):
            return all(self.is_c_char(t) for t in p.targets)
        return char_compare(p, self.is_c_char, self._is_c_text)

    def _weight(self, child: ast.AST) -> float:
        weight, node = 1.0, self.parent.get(id(child))
        while node is not None:
            if isinstance(node, ast.While) or (
                isinstance(node, ast.For) and child is not node.iter
            ):
                weight *= 10
            elif isinstance(node, ast.If) and child is not node.test:
                weight /= 2
            child, node = node, self.parent.get(id(node))
        return weight

    def _is_c(self, node: ast.AST) -> bool:
        """Is the value of *node* a C number in the generated code?"""
        if isinstance(node, ast.Constant):
            return type(node.value) is float or const_int(node) is not None
        if isinstance(node, ast.Name):
            return node.id not in self.exact and self.env.get(node.id) in (
                "float", "index", "long")
        if isinstance(node, ast.UnaryOp):
            return self._is_c(node.operand) and (
                isinstance(node.op, (ast.USub, ast.UAdd))
                or isinstance(node.op, ast.Invert) and self.bounds_of(node) is not None)
        if self._c_function(node):
            return all(self._is_c(a) for a in node.args)
        if self._power_in_c(node):
            return self._is_c(node.left)
        if isinstance(node, ast.BinOp):
            return self._int_in_c(node) or (
                isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div))
                and self._is_c(node.left) and self._is_c(node.right)
            )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in ("min", "max", "abs"):
                return self._int_in_c(node)
            return node.func.id in ("len", "ord", "float") and self._builtin(node.func.id)
        if isinstance(node, ast.Subscript):
            return self.kind(node.value) in ("mv1", "mv2") or self._is_item(node)
        return isinstance(node, ast.IfExp) and self._int_in_c(node)

    def _is_item(self, node: ast.Subscript) -> bool:
        """An item of bytes or of a list of floats."""
        return (
            isinstance(node.value, ast.Name) and isinstance(node.ctx, ast.Load)
            and self.env.get(node.value.id) in _ITEMS and self.kind(node.slice) == "int"
        )

    def _reads_items(self, use: ast.Name) -> bool:
        """Is nothing but the length and the items used here?"""
        p = self.parent.get(id(use))
        if isinstance(p, ast.Subscript):
            return (
                p.value is use and self._is_item(p) and self.bounds_of(p.slice) is not None)
        return (
            isinstance(p, ast.Call) and isinstance(p.func, ast.Name) and p.func.id == "len"
            and self._builtin("len") and p.args == [use] and not p.keywords
        )

    def _c_function(self, node: ast.AST) -> Optional[str]:
        return self.owner.math_function(node, self.facts.shadow)

    def _power_in_c(self, node: ast.AST) -> bool:
        """``x ** 2`` of a float, see :mod:`pytopyx.libm`."""
        return (
            isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow)
            and const_int(node.right) is not None
            and 0 <= const_int(node.right) <= MAX_EXPONENT
            and self.kind(node) == "float"
        )

    def _int_in_c(self, node: ast.AST) -> bool:
        """Is *node* an int that is calculated in C, being small enough?"""
        if self.bounds_of(node) is None:
            return False
        if isinstance(node, ast.BinOp):
            parts = [node.left, node.right]
        elif isinstance(node, ast.Call) and node.func.id != "len":
            parts = node.args
        elif isinstance(node, ast.IfExp):
            parts = [node.body, node.orelse]
        else:
            return False
        return all(self._is_c(p) and self.bounds_of(p) is not None for p in parts)

    def in_c(self, use: ast.AST) -> bool:
        """Can the C value of *use* be used without making it an object?"""
        if self.env.get(getattr(use, "id", "")) in _ITEMS:
            return self._reads_items(use)
        if self.is_c_char(use):
            return self.char_in_c(use)
        child, parent = use, self.parent.get(id(use))
        while parent is not None:
            if isinstance(parent, ast.UnaryOp):
                if isinstance(parent.op, ast.Not):
                    return True
                if isinstance(parent.op, ast.Invert) and self.bounds_of(parent) is None:
                    return False
            elif self._power_in_c(parent):
                return parent.left is child
            elif self._c_function(parent):
                return child is not parent.func and all(self._is_c(a) for a in parent.args)
            elif isinstance(parent, ast.IfExp) and parent.test is child:
                return True
            elif self._int_in_c(parent):
                pass
            elif isinstance(parent, ast.BinOp):
                other = parent.right if parent.left is child else parent.left
                if not self._is_c(other):
                    return False
                if not isinstance(parent.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
                    return False
                if "float" in (self.kind(child), self.kind(other)):
                    return True
                if isinstance(parent.op, ast.Div):
                    return True
                if isinstance(parent.op, ast.Mult) and const_int(other) is None:
                    return False  # may leave 64 bits, so Python multiplies
            elif isinstance(parent, ast.Compare):
                if self.kind(child) == "int" and not self._exact(child) and any(
                    self.kind(x) == "float" for x in (parent.left, *parent.comparators)
                ):
                    return False
                return all(
                    self._is_c(x) for x in (parent.left, *parent.comparators)
                    if x is not child
                ) and not any(
                    isinstance(op, (ast.In, ast.NotIn, ast.Is, ast.IsNot))
                    for op in parent.ops
                )
            elif isinstance(parent, ast.Subscript):
                return parent.slice is child and self.kind(parent.value) != "dict"
            elif isinstance(parent, ast.Slice):
                return True
            elif isinstance(parent, ast.Tuple):
                g = self.parent.get(id(parent))
                if isinstance(g, ast.Assign):
                    return any(
                        v is child and self._stays_in_c(child, [t]) for t, v in pairs_of(g) or ())
                return (
                    isinstance(g, ast.Subscript) and g.slice is parent
                    and self._is_c(g)
                )
            elif isinstance(parent, ast.Call):
                f = parent.func
                return (
                    isinstance(f, ast.Name) and f.id in ("float", "range")
                    and self._builtin(f.id)
                )
            elif isinstance(parent, (ast.If, ast.While)):
                return parent.test is child
            elif isinstance(parent, ast.Assign):
                return self._stays_in_c(child, parent.targets)
            elif isinstance(parent, ast.AugAssign):
                if not isinstance(parent.target, ast.Name):
                    return False
                target = self.env.get(parent.target.id)
                return target == "long" or (
                    target == "float"
                    and isinstance(parent.op, (ast.Add, ast.Sub, ast.Mult, ast.Div))
                )
            else:
                return False
            child, parent = parent, self.parent.get(id(parent))
        return False

    def _stays_in_c(self, value: ast.expr, targets: List[ast.expr]) -> bool:
        want = {"float": "float", "int": "long"}.get(self.kind(value), "")
        return all(isinstance(t, ast.Name) and self.env.get(t.id) == want for t in targets)

    def _inside_own_loop(self, use: ast.AST, name: str) -> bool:
        child, parent = use, self.parent.get(id(use))
        while parent is not None:
            if (
                isinstance(parent, ast.For)
                and isinstance(parent.target, ast.Name)
                and parent.target.id == name
                and any(child is s for s in parent.body)
            ):
                return True
            child, parent = parent, self.parent.get(id(parent))
        return False

    def _buffer_use_ok(self, use: ast.AST, kind: str) -> bool:
        p = self.parent.get(id(use))
        if isinstance(p, ast.Subscript) and p.value is use:
            parts = p.slice.elts if isinstance(p.slice, ast.Tuple) else [p.slice]
            return len(parts) == (1 if kind == "mv1" else 2) and all(
                self._int_like(x) for x in parts
            )
        if isinstance(p, ast.Call) and isinstance(p.func, ast.Name):
            return p.func.id == "len" and self._builtin("len")
        if isinstance(p, ast.Attribute) and p.attr == "shape":
            g = self.parent.get(id(p))
            return (
                isinstance(g, ast.Subscript) and g.value is p
                and const_int(g.slice) is not None
            )
        return False

    def _int_like(self, node: ast.AST) -> bool:
        """An expression that can only be an int (never an array or tuple)."""
        if self.kind(node) in ("int", "index"):
            return True
        if isinstance(node, ast.BinOp):
            return self._int_like(node.left) and self._int_like(node.right)
        if isinstance(node, ast.Name):
            # ``range(n)`` in the same function rejects anything but an int.
            if node.id in self.range_args and self._builtin("range"):
                return len(self.bindings.get(node.id, ())) == 0
        return False

    # -- expression kinds --------------------------------------------------------
    def _builtin(self, name: str) -> bool:
        return name not in self.facts.shadow and self.owner.is_builtin(name)

    def _range_kind(self, loop: ast.For) -> str:
        if not self._builtin("range"):
            return UNKNOWN
        args = loop.iter.args
        if loop.target.id in self.object_counters:
            return "int"
        for a in args:
            v = const_int(a)
            if v is not None and abs(v) > INT64 // 2:
                return "int"
        if len(args) == 3 and not const_int(args[2]):
            return "int"
        if len(args) >= 2 and id(loop) not in self.startable:
            return "int"
        return "index"

    # -- bounds of ints ----------------------------------------------------------
    def _find_bounds(self) -> Dict[str, Tuple[int, int]]:
        """Bounds of every local int that has some.

        They follow from the values assigned.  A name may also be changed by
        bounded steps (``n += 1``): no loop runs more than MAX_ITERATIONS
        times.  For ints that depend on each other any other way a range is
        tried, see :meth:`_closed_bounds`.
        """
        known = self.bounds = {
            n: (-self.limit, self.limit) for n, k in self.checked.items() if k == "index"
        }
        todo = [
            n for n in self.bindings
            if self.env[n] in ("int", "index") and n not in known
        ]
        found = True
        while found:
            found = False
            for name in list(todo):
                bounds = self._name_bounds(name)
                if bounds is not None:
                    known[name] = bounds
                    todo.remove(name)
                    found = True
            if not found and todo:
                closed = self._closed_bounds(known, todo)
                known.update(closed)
                self.bounds = known
                todo = [n for n in todo if n not in closed]
                found = bool(closed and todo)
        return known

    def _closed_bounds(self, known, todo: List[str]) -> Dict[str, Tuple[int, int]]:
        """Bounds of names like ``crc = crc >> 1 ^ poly``.

        A range is right for some names if every value assigned to one of them
        stays in the range as long as all of them were in it before."""
        if self._shrinking is None:
            self._shrinking = any(
                isinstance(n, (ast.BinOp, ast.AugAssign)) and isinstance(n.op, (
                    ast.BitAnd, ast.BitOr, ast.BitXor, ast.RShift, ast.FloorDiv, ast.Mod))
                for n, _ in self.nodes
            )
        if not self._shrinking:
            return {}
        tops = {self.limit, *(
            _power_of_two(const_int(n)) - 1 for n, _ in self.nodes if const_int(n) is not None)}
        for top in sorted(t for t in tops if 1 < t <= INT64 // 2):
            for low in (0, -top - 1):
                names = list(todo)
                while names:
                    self.bounds = {**known, **{n: (low, top) for n in names}}
                    values = {n: self._name_bounds(n) for n in names}
                    kept = [n for n, v in values.items() if v and low <= v[0] and v[1] <= top]
                    if len(kept) == len(names):
                        return {n: (low, top) for n in names}
                    names = kept
        return {}

    def _times(self, value: ast.AST) -> int:
        """At most how often a call of the function assigns *value*."""
        if id(value) not in self.parent:  # of ``n += value``, see _collect
            value = value.right
        times = 1
        child, parent = value, self.parent.get(id(value))
        while parent is not None:
            if isinstance(parent, (ast.While, ast.AsyncFor)):
                return MAX_ITERATIONS
            if isinstance(parent, ast.For) and child is not parent.iter:
                times *= self._trips(parent)
            child, parent = parent, self.parent.get(id(parent))
        return min(times, MAX_ITERATIONS)

    def _trips(self, loop: ast.For) -> int:
        """At most how often the body of *loop* runs."""
        args = loop.iter.args if is_range_call(loop.iter) and self._builtin("range") else []
        step = const_int(args[2]) if len(args) == 3 else 1
        start = self.bounds_of(args[0]) if len(args) > 1 else (0, 0)
        stop = self.bounds_of(args[min(len(args), 2) - 1]) if args else None
        if not step or start is None or stop is None:
            return MAX_ITERATIONS
        way = stop[1] - start[0] if step > 0 else start[1] - stop[0]
        return max(0, -(-way // abs(step)))

    def _name_bounds(self, name: str) -> Optional[Tuple[int, int]]:
        lo: List[int] = []
        hi: List[int] = []
        down = up = 0
        if self.checked.get(name) == "long":  # an argument the function changes
            lo.append(-self.limit)
            hi.append(self.limit)
        for v in self.bindings[name]:
            if isinstance(v, ast.For):
                values = [self._loop_bounds(v)]
            else:
                step = self._step(name, v)
                if step is not None:
                    times = self._times(v) if any(step) else 0
                    down += min(step[0], 0) * times
                    up += max(step[1], 0) * times
                    continue
                values = [self.bounds_of(x) for x in self._new_values(name, v)]
            for b in values:
                if b is None:
                    return None
                lo.append(b[0])
                hi.append(b[1])
        if not lo or min(lo) + down < -INT64 or max(hi) + up > INT64:
            return None
        return min(lo) + down, max(hi) + up

    def _is_name(self, node: ast.AST, name: str) -> bool:
        return isinstance(node, ast.Name) and node.id == name and name not in self.exact

    def _step(self, name: str, node: ast.AST) -> Optional[Tuple[int, int]]:
        """Bounds of what ``name + a - b`` adds to the variable *name*."""
        if self._is_name(node, name):
            return 0, 0
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, (ast.Add, ast.Sub)):
            return None
        a, b = self._step(name, node.left), self.bounds_of(node.right)
        if a is None and isinstance(node.op, ast.Add):
            a, b = self._step(name, node.right), self.bounds_of(node.left)
        return combine(a, node.op, b) if a and b else None

    def _new_values(self, name: str, node: ast.AST) -> List[ast.AST]:
        """The part of ``max(name, x)`` that is not the old value."""
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("min", "max") and self.kind(node) == "int"
        ):
            rest = [a for a in node.args if not self._is_name(a, name)]
            if rest and len(rest) < len(node.args):
                return rest
        return [node]

    def _loop_bounds(self, loop: ast.For) -> Optional[Tuple[int, int]]:
        args = loop.iter.args
        start = (0, 0) if len(args) == 1 else self.bounds_of(args[0])
        stop = self.bounds_of(args[0] if len(args) == 1 else args[1])
        step = const_int(args[2]) if len(args) == 3 else 1
        if start is None or not step:
            return None
        lo, hi = start
        if step > 0:
            hi = hi + step * MAX_ITERATIONS
            if stop is not None:
                hi = max(start[0], min(hi, stop[1] - 1))
        else:
            lo = lo + step * MAX_ITERATIONS
            if stop is not None:
                lo = min(start[1], max(lo, stop[0] + 1))
        return (lo, hi) if -INT64 <= lo and hi <= INT64 else None

    def bounds_of(self, node: ast.AST) -> Optional[Tuple[int, int]]:
        """Bounds of an expression that certainly is an int (or a bool)."""
        if isinstance(node, _Count):
            return (0, MAX_LEN) if self.kind(node) == "int" else None
        v = const_int(node)
        if v is not None:
            return (v, v) if abs(v) <= INT64 // 2 else None
        if isinstance(node, ast.Constant):
            return (0, 1) if isinstance(node.value, bool) else None
        if isinstance(node, ast.Name):
            if node.id in self.exact:
                return (-self.limit, self.limit) if self.exact[node.id] == "int" else None
            return self.bounds.get(node.id)
        if isinstance(node, ast.Compare):
            return (0, 1) if self.kind(node) == "bool" else None
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                return 0, 1
            r = self.bounds_of(node.operand)
            if r is None or isinstance(node.op, ast.UAdd):
                return r
            return (-r[1], -r[0]) if isinstance(node.op, ast.USub) else (~r[1], ~r[0])
        if isinstance(node, ast.BinOp):
            b = self.bounds_of(node.right)
            if b and isinstance(node.op, ast.Mod):
                return combine(b, node.op, b) if self.kind(node.left) == "int" else None
            a = self.bounds_of(node.left)
            if isinstance(node.op, ast.BitAnd) and self.kind(node) == "int":
                # ``n & 255`` is small, whatever *n* is.
                if a is None and b and b[0] >= 0:
                    a = b
                elif b is None and a and a[0] >= 0:
                    b = a
            return combine(a, node.op, b) if a and b else None
        if isinstance(node, ast.IfExp):
            return hull([self.bounds_of(node.body), self.bounds_of(node.orelse)])
        if isinstance(node, ast.Subscript):
            if self._shape_of_buffer(node):
                return 0, self._length(node.value.value)
            return (0, 255) if self.kind(node) == "int" and self._is_item(node) else None
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and self._builtin(node.func.id) and node.args and not node.keywords
            and not any(isinstance(a, ast.Starred) for a in node.args)
        ):
            return call_bounds(node, self.bounds_of, self._length)
        return None

    def _length(self, node: ast.AST) -> int:
        name = node.id if isinstance(node, ast.Name) else ""
        return self.facts.lengths.get(name, MAX_LEN)

    def _exact(self, node: ast.AST) -> bool:
        """Is the int *node* the same number as a C double?"""
        b = self.bounds_of(node)
        if b is not None and max(map(abs, b)) <= MAX_EXACT:
            return True
        # Lengths are, there is not that much memory.
        return not any(
            isinstance(n, ast.Name) and self.env.get(n.id) == "long"
            for n in ast.walk(node)
        )

    def kind(self, node: ast.AST) -> Optional[str]:
        """Exact Python type of an expression; None while still unknown."""
        if isinstance(node, ast.Constant):
            t = type(node.value)
            if self.CHARS and is_char_literal(node):
                return "char"
            if t in (bool, int, float, str):
                return t.__name__
            return UNKNOWN
        if isinstance(node, ast.Name):
            if node.id in self.exact:
                return self.exact[node.id]
            if node.id in self.env:
                k = self.env[node.id]
                return "int" if k in ("index", "long") else k
            if node.id not in self.facts.shadow:
                if self.owner.math_direct.get(node.id) in _MATH_CONST:
                    return "float"
            return UNKNOWN
        if isinstance(node, ast.BinOp):
            return self._binop_kind(node)
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                return "bool"
            k = self.kind(node.operand)
            if k == "float":
                return UNKNOWN if isinstance(node.op, ast.Invert) else "float"
            return "int" if k in ("int", "index", "bool") else (None if k is None else UNKNOWN)
        if isinstance(node, ast.IfExp):
            return self._join(self.kind(node.body), self.kind(node.orelse))
        if isinstance(node, ast.BoolOp):
            out: Optional[str] = None
            for v in node.values:
                out = self._join(out, self.kind(v))
            return out
        if isinstance(node, ast.Compare):
            kinds = [self.kind(x) for x in (node.left, *node.comparators)]
            if all(k in _NUM or k in _TEXT for k in kinds):
                return "bool"
            return None if None in kinds else UNKNOWN
        if isinstance(node, ast.NamedExpr):
            return self.kind(node.value)
        if isinstance(node, ast.JoinedStr):
            return "str"
        if isinstance(node, (ast.List, ast.ListComp)):
            return "list"
        if isinstance(node, (ast.Dict, ast.DictComp)):
            return "dict"
        if isinstance(node, (ast.Set, ast.SetComp)):
            return "set"
        if isinstance(node, ast.Subscript):
            base = self.kind(node.value)
            if base is None:
                return None
            if base in _TEXT:
                if self.CHARS and self.kind(node.slice) in _NUM:
                    return "char"
                return "str"
            if base in ("mv1", "mv2"):
                return "float"
            if base in _ITEMS:
                if self.kind(node.slice) is None:
                    return None
                return _ITEMS[base] if self._is_item(node) else UNKNOWN
            if self._shape_of_buffer(node):
                return "int"
            return UNKNOWN
        if isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name):
                owner = node.value.id
                if owner == self.facts.self_name and node.attr in self.facts.self_attrs:
                    return "float"
                if (
                    owner in self.owner.math_names
                    and owner not in self.facts.shadow
                    and node.attr in _MATH_CONST
                ):
                    return "float"
            return UNKNOWN
        if isinstance(node, ast.Call):
            return self._call_kind(node)
        if isinstance(node, (_Item, _Count)):
            k = self.kind(node.value)
            if k in _TEXT:
                return "char" if isinstance(node, _Item) else "int"
            return None if k is None else UNKNOWN
        return UNKNOWN

    def _shape_of_buffer(self, node: ast.Subscript) -> bool:
        v = node.value
        return (
            isinstance(v, ast.Attribute)
            and v.attr == "shape"
            and self.kind(v.value) in ("mv1", "mv2")
        )

    def _binop_kind(self, node: ast.BinOp) -> Optional[str]:
        a, b = self.kind(node.left), self.kind(node.right)
        if a is None or b is None:
            return None
        op = node.op
        if a in _TEXT:
            if isinstance(op, ast.Add) and b in _TEXT:
                return "str"
            if isinstance(op, ast.Mult) and b in ("int", "index", "bool"):
                return "str"
            if isinstance(op, ast.Mod) and (b in _CTYPE or b in _NUM):
                return "str"
            return UNKNOWN
        if a not in _NUM or b not in _NUM:
            return UNKNOWN
        if isinstance(op, ast.Div):
            return "float"
        if isinstance(op, ast.Pow):
            e = const_int(node.right)
            if e is None or e < 0:
                return UNKNOWN
            return "float" if a == "float" else "int"
        if isinstance(op, (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Mod)):
            return "float" if "float" in (a, b) else "int"
        if isinstance(op, (ast.LShift, ast.RShift)) and "float" not in (a, b):
            return "int"
        if isinstance(op, (ast.BitAnd, ast.BitOr, ast.BitXor)) and "float" not in (a, b):
            return "bool" if a == b == "bool" else "int"
        return UNKNOWN

    def _call_kind(self, node: ast.Call) -> Optional[str]:
        f = node.func
        if isinstance(f, ast.Name):
            if f.id in self.facts.shadow:
                return UNKNOWN
            if self.owner.c_functions.get(f.id):
                return "float"
            if self.owner.math_direct.get(f.id) in _MATH_FLOAT:
                return "float"
            if self._builtin(f.id) and not node.keywords:
                if f.id in ("float", "int", "bool"):
                    return f.id
                if f.id in ("len", "ord"):
                    return "int"
                if f.id in ("isinstance", "callable", "hasattr"):
                    return "bool"
                if f.id in ("sorted", "list"):
                    return "list"
                if f.id in ("dict", "set"):
                    return f.id
                if f.id in ("repr", "chr"):
                    return UNKNOWN  # __repr__ may return a str subclass
                if f.id == "abs" and len(node.args) == 1:
                    k = self.kind(node.args[0])
                    return "int" if k in ("bool", "index") else (
                        k if k in (None, "int", "float") else UNKNOWN)
                if f.id == "round" and node.args:
                    k = self.kind(node.args[0])
                    if k in _NUM:
                        if len(node.args) == 1:
                            return "int"
                        d = const_int(node.args[1])
                        return UNKNOWN if d is None else ("float" if k == "float" else "int")
                    return None if k is None else UNKNOWN
                if f.id in ("min", "max") and len(node.args) >= 2:
                    if any(isinstance(a, ast.Starred) for a in node.args):
                        return UNKNOWN
                    out: Optional[str] = None
                    for a in node.args:
                        out = self._join(out, self.kind(a))
                    if out in _TEXT:
                        return "str"
                    return out if out in (None, "float", "int") else UNKNOWN
            return self._numpy_kind(node)
        if isinstance(f, ast.Attribute):
            if isinstance(f.value, ast.Name) and f.value.id not in self.facts.shadow:
                if f.value.id in self.owner.math_names and f.attr in _MATH_FLOAT:
                    return "float"
            if self.owner.c_functions and self.owner.c_functions.get(ast.unparse(f)):
                return "float"
            base = self.kind(f.value)
            if base is None:
                return None
            if base in _TEXT:
                return _STR_METHODS.get(f.attr, UNKNOWN)
            if base == "dict" and f.attr == "copy" or base == "list" and f.attr == "copy":
                return base
            return self._numpy_kind(node)
        return UNKNOWN

    # -- numpy --------------------------------------------------------------------
    def _numpy_kind(self, call: ast.Call) -> str:
        """``mv1``/``mv2`` for constructors that certainly make float64 arrays."""
        owner = self.owner
        if not owner.trust or owner.resolver is None:
            return UNKNOWN
        f = call.func
        if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
            if f.value.id in self.facts.shadow or not owner.resolver.is_numpy_module(f.value.id):
                return UNKNOWN
            attr = f.attr
        elif isinstance(f, ast.Name) and f.id not in self.facts.shadow:
            attr = owner.resolver.numpy_direct_name(f.id)
        else:
            return UNKNOWN
        args = list(call.args)
        dtype = None
        for kw in call.keywords:
            if kw.arg != "dtype":
                return UNKNOWN
            dtype = kw.value
        if attr in ("zeros", "ones", "empty") and len(args) == 2 and dtype is None:
            dtype = args.pop()
        if dtype is not None and not self._is_float64(dtype):
            return UNKNOWN
        if attr in ("zeros", "ones", "empty") and len(args) == 1:
            return self._shape_kind(args[0])
        if attr == "full" and len(args) == 2:
            if dtype is None and self.kind(args[1]) != "float":
                return UNKNOWN
            return self._shape_kind(args[0])
        if attr == "arange" and 1 <= len(args) <= 3:
            kinds = [self.kind(a) for a in args]
            if all(k in _NUM for k in kinds) and (dtype is not None or "float" in kinds):
                return "mv1"
        if attr == "linspace" and 2 <= len(args) <= 3:
            if all(self.kind(a) in _NUM for a in args[:2]):
                return "mv1"
        if attr == "array" and len(args) == 1:
            return self._literal_array(args[0], dtype is not None)
        return UNKNOWN

    def _is_float64(self, dtype: ast.AST) -> bool:
        if isinstance(dtype, ast.Name):
            return dtype.id == "float" and self._builtin("float")
        if isinstance(dtype, ast.Constant):
            return dtype.value in ("float64", "double", "float")
        return isinstance(dtype, ast.Attribute) and dtype.attr in ("float64", "double")

    def _shape_kind(self, shape: ast.AST) -> str:
        if isinstance(shape, (ast.Tuple, ast.List)):
            if all(self._int_like(e) for e in shape.elts):
                return {1: "mv1", 2: "mv2"}.get(len(shape.elts), UNKNOWN)
            return UNKNOWN
        return "mv1" if self._int_like(shape) else UNKNOWN

    def _literal_array(self, node: ast.AST, typed: bool) -> str:
        ok = ("float", "int", "index") if typed else ("float",)
        if not isinstance(node, (ast.List, ast.Tuple)) or not node.elts:
            return UNKNOWN
        if all(self.kind(e) in ok for e in node.elts):
            return "mv1"
        rows = node.elts
        if all(isinstance(r, (ast.List, ast.Tuple)) and r.elts for r in rows):
            if len({len(r.elts) for r in rows}) == 1 and all(
                self.kind(e) in ok for r in rows for e in r.elts
            ):
                return "mv2"
        return UNKNOWN


# ----------------------------------------------------------------------
# A second body for arguments of known types
# ----------------------------------------------------------------------

class _Rename(ast.NodeTransformer):
    """Rename variables; *only* limits it to the given ``Name`` nodes."""

    def __init__(self, names: Dict[str, str], only: Optional[Set[int]] = None) -> None:
        self.names = names
        self.only = only

    def visit_Name(self, node: ast.Name) -> ast.Name:
        if node.id in self.names and (self.only is None or id(node) in self.only):
            node.id = self.names[node.id]
        return node


class _Specializer:
    """Builds the :class:`FastBody` of a function, if it is worth having."""

    #: larger functions are not duplicated.
    MAX_NODES = 3000
    #: added to the names of the C variables.
    SUFFIX = "__c"

    def __init__(self, owner: ProvenTypes, facts: FunctionFacts) -> None:
        self.owner = owner
        self.facts = facts
        self.node = facts.node
        self.base = _FunctionProver(owner, facts, original=True)
        #: ints are checked against SMALL, so that products of them fit into C.
        self.small = False

    def _possible(self) -> bool:
        node, facts, base = self.node, self.facts, self.base
        return not (
            not isinstance(node, ast.FunctionDef)
            or facts.as_cpdef or facts.self_name
            or base.has_closure or base.is_generator
            or getattr(node, "type_params", None)
            or not all(base._builtin(n) for n in ("type", "int", "float"))
            or len(base.nodes) > self.MAX_NODES
            or any(
                isinstance(n, (ast.Global, ast.Nonlocal, ast.Delete))
                or isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id in _NAMESPACE_CALLS
                for n, _ in base.nodes
            )
        )

    def build(self) -> Optional[FastBody]:
        node, base = self.node, self.base
        if self.facts.typed_args or not self._possible():
            return None
        base._collect()
        a = node.args
        wanted: Dict[str, str] = {}
        for p in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
            guess = self._guess(p)
            if guess is not None and p.arg not in base.captured:
                wanted[p.arg] = guess
        while wanted:
            fast, prover, useless = self._try(wanted)
            if useless:
                for name in useless:
                    del wanted[name]
                continue
            return fast if self._pays_off(fast, prover) else None
        return None

    def _guess(self, param: ast.arg) -> Optional[str]:
        """What an argument is, judging by how it is used."""
        base = self.base
        if any(v is None for v in base.bindings.get(param.arg, ())):
            return None
        if (
            isinstance(param.annotation, ast.Name) and param.annotation.id == "int"
            or self._is_index(param.arg, set()) or self._has_bits(param.arg)
        ):
            return "long" if param.arg in base.bindings else "index"
        if self.owner._is_float_annotation(param.annotation):
            return "float"
        return "float" if self._calculated(param.arg, set()) else None

    def _calculated(self, name: str, seen: Set[str]) -> bool:
        """Is *name*, or a variable that gets its value, calculated with?"""
        base = self.base
        seen.add(name)
        for n in base._loads(name):
            p = base.parent.get(id(n))
            if isinstance(
                p, (ast.BinOp, ast.UnaryOp, ast.Compare, ast.AugAssign)
            ) or base._c_function(p) is not None:
                return True
            if isinstance(p, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id not in seen and self._calculated(t.id, seen)
                for t in p.targets
            ):
                return True
        return False

    def _has_bits(self, name: str) -> bool:
        """Is *name* an operand of a bit operation?"""
        parents = [self.base.parent.get(id(n)) for n in self.base._loads(name)]
        parents += [
            n for n, _ in self.base.nodes
            if isinstance(n, ast.AugAssign) and getattr(n.target, "id", None) == name]
        return any(
            isinstance(p, (ast.BinOp, ast.AugAssign)) and isinstance(p.op, _BIT_OPS)
            for p in parents)

    def _is_index(self, name: str, seen: Set[str]) -> bool:
        """Is *name*, or something calculated from it, used as an index?"""
        base = self.base
        seen.add(name)
        for n in base._loads(name):
            p = base.parent.get(id(n))
            while isinstance(p, (ast.BinOp, ast.UnaryOp)) or (
                isinstance(p, ast.Call) and isinstance(p.func, ast.Name)
                and p.func.id in ("min", "max", "abs") and n is not p.func
            ):
                if isinstance(p, ast.BinOp) and isinstance(p.op, (ast.Div, ast.Pow)):
                    break
                n, p = p, base.parent.get(id(p))
            if is_range_call(p) or isinstance(p, ast.Slice):
                return True
            if isinstance(p, ast.Tuple):
                n, p = p, base.parent.get(id(p))
            if isinstance(p, ast.Subscript) and p.slice is n:
                return True
            if isinstance(p, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id not in seen
                and self._is_index(t.id, seen) for t in p.targets
            ):
                return True
        return False

    def _try(self, wanted: Dict[str, str]):
        """Analyse a copy of the function with the arguments *wanted* typed.
        Returns the body, its prover and the arguments that gain nothing."""
        used = _all_names(self.node)
        cname = {}
        for name in wanted:
            c = name + self.SUFFIX
            while c in used:
                c += "c"
            cname[name] = c
        # A str is the same object in C, so all its uses take the C variable.
        rebound = {n for n in wanted if n in self.base.bindings or wanted[n] == "str"}

        # First with every use taken from the C variable, ...
        prover = self._trial(wanted, cname)
        missed = 0 if self.small or "index" not in wanted.values() else self._missed(prover)
        if missed:
            self.small = True
            other = self._trial(wanted, cname)
            self.small = self._missed(other) < missed
            prover = other if self.small else prover
        useless = {n for n in wanted if cname[n] not in prover.facts.kinds}
        if useless:
            return None, prover, useless
        in_c = {}
        for name in wanted:
            uses = list(prover._loads(cname[name]))
            in_c[name] = [prover.in_c(u) for u in uses]
            if name not in rebound and not any(in_c[name]):
                useless.add(name)
        if useless:
            return None, prover, useless
        number = self._ints_too(prover, {
            n: cname[n] for n, k in wanted.items() if k == "float" and n not in rebound})

        # ... then with the original object wherever an object is needed.
        body = copy_tree(self.node)
        only: Set[int] = set()
        order = _FunctionProver(self.owner, FunctionFacts(body, self.facts.qual))
        for name in wanted:
            if name in rebound:
                only.update(
                    id(n) for n, _ in order.nodes
                    if isinstance(n, ast.Name) and n.id == name
                )
            else:
                only.update(
                    id(u) for u, c in zip(order._loads(name), in_c[name]) if c
                )
        _Rename(cname, only).visit(ast.Module(body.body, []))
        exact = {
            n: "int" if k == "index" else "float" for n, k in wanted.items()
            if n not in rebound and n not in number and k not in _ITEMS
        }
        prover = self._prove(body, wanted, cname, exact)
        facts = prover.facts
        useless = {n for n in wanted if cname[n] not in facts.kinds}
        if useless:
            return None, prover, useless

        fast = FastBody(body, facts)
        fast.falls_through = prover.falls_through
        fast.checks = {
            n: (cname[n], ("small" if self.small else "int") if k in ("index", "long")
                else number.get(n, k))
            for n, k in wanted.items()
        }
        fast.renamed = {c: n for n, c in cname.items()}
        # Both bodies share one set of variables, so a name with another type
        # in this body needs a variable of its own.
        own = {}
        for name, kind in facts.kinds.items():
            if name not in fast.renamed and self.facts.kinds.get(name) != kind:
                own[name] = name + self.SUFFIX
                while own[name] in used or own[name] in fast.renamed:
                    own[name] += "c"
        # The other way round: typed there, an object here.
        for name in self.facts.kinds:
            if name not in facts.kinds:
                own[name] = name + "__o"
                while own[name] in used:
                    own[name] += "o"
        _Rename(own).visit(ast.Module(body.body, []))
        facts.kinds = {own.get(n, n): k for n, k in facts.kinds.items()}
        facts.intervals = {own.get(n, n): v for n, v in facts.intervals.items()}
        fast.renamed.update({c: n for n, c in own.items() if c in facts.kinds})
        for table in ("env", "exact", "bindings", "bounds"):
            setattr(prover, table, {
                own.get(n, n): v for n, v in getattr(prover, table).items()})
        return fast, prover, set()

    def _trial(self, wanted, cname) -> _FunctionProver:
        trial = copy_tree(self.node)
        _Rename(cname).visit(ast.Module(trial.body, []))
        return self._prove(trial, wanted, cname, {})

    @staticmethod
    def _missed(prover: _FunctionProver) -> int:
        """Number of int calculations in loops that are left to Python."""
        return sum(
            1 for n, _ in prover.nodes if prover._weight(n) >= 5 and (
                isinstance(n, ast.BinOp) and prover.kind(n) == "int" and not prover._is_c(n)
                or isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name)
                and prover.env.get(n.target.id) == "int")
        )

    def _prove(self, node, wanted, cname, exact) -> _FunctionProver:
        facts = FunctionFacts(node, self.facts.qual)
        facts.shadow = set(self.facts.shadow)
        facts.is_nested = self.facts.is_nested
        facts.checked = True
        node.args.kwonlyargs = [
            *node.args.kwonlyargs, *(ast.arg(cname[n]) for n in wanted)
        ]
        node.args.kw_defaults = [*node.args.kw_defaults, *(None for _ in wanted)]
        node._ptp_facts = facts
        prover = _FunctionProver(
            self.owner, facts, {cname[n]: k for n, k in wanted.items()}, exact
        )
        if self.small:
            prover.limit = SMALL
        prover.prove()
        facts.typed_args = {}
        return prover

    def _ints_too(self, prover: _FunctionProver, args: Dict[str, str]) -> Dict[str, str]:
        """Which of the float arguments *args* (with their C names) may be given
        as ints with the same result, and the tests for that."""
        given = {n: self._given(prover, [c]) for n, c in args.items()}

        def fine(name: str, other: str) -> bool:
            ints = given[name] | given[other]
            return all(self._int_stays_out(prover, n, ints) for n in given[name])

        tests: Dict[str, str] = {}
        for name in args:
            if fine(name, name):
                # Of ``x - y`` only one may be an int: two of them give an int.
                floats = [n for n in tests if not (fine(name, n) and fine(n, name))]
                tests[name] = "number" if not floats else "(type({0}) is float or %s)" % (
                    " and ".join([*(f"type({n}) is not int" for n in floats), CHECKS["int"]]))
        return tests

    @staticmethod
    def _given(prover: _FunctionProver, names: List[str]) -> Set[str]:
        """*names* and the variables their values are assigned to: ``h = height``."""
        found, left = set(), list(names)
        while left:
            name = left.pop()
            if name in found:
                continue
            found.add(name)
            for use in prover._loads(name):
                p = prover.parent.get(id(use))
                if isinstance(p, ast.Assign) and p.value is use:
                    left += [t.id for t in p.targets if isinstance(t, ast.Name)]
        return found

    def _int_stays_out(self, prover: _FunctionProver, name: str, ints: Set[str]) -> bool:
        """Is *name* only used where an int gives the same as a float?"""
        return prover.env.get(name) == "float" and all(
            self._same_for_int(prover, u, ints) for u in prover._loads(name)
        ) and all(
            isinstance(n.op, (ast.Add, ast.Sub, ast.Mult, ast.Div))
            and prover.kind(n.value) == "float" and getattr(n.value, "id", None) not in ints
            for n, _ in prover.nodes
            if isinstance(n, ast.AugAssign) and getattr(n.target, "id", None) == name
        )

    def _same_for_int(self, prover: _FunctionProver, use: ast.Name, ints: Set[str]) -> bool:
        """Does the use give the same result if an int was made a float? All
        variables of *ints* may be ints."""
        p = prover.parent.get(id(use))
        if isinstance(p, ast.Assign) and p.value is use:
            return all(isinstance(t, ast.Name) for t in p.targets)
        if isinstance(p, ast.BinOp):
            other = p.right if p.left is use else p.left
            return (
                isinstance(p.op, (ast.Add, ast.Sub, ast.Mult, ast.Div))
                and prover._is_c(other) and prover.kind(other) == "float"
                and getattr(other, "id", None) not in ints
                and not any(
                    isinstance(n, ast.Name) and n.id == use.id for n in ast.walk(other)
                )
            )
        if isinstance(p, ast.Compare) or prover._c_function(p):
            return prover.in_c(use)
        if isinstance(p, ast.AugAssign):
            return prover.in_c(use) and getattr(p.target, "id", None) not in ints
        return False

    def _pays_off(self, fast: FastBody, prover: _FunctionProver) -> bool:
        """Is more calculated in C than in the ordinary body?"""
        def score(p: _FunctionProver) -> int:
            ints = sum(
                1 if isinstance(n, ast.BinOp) else 2
                for n, _ in p.nodes if p._weight(n) >= 5 and (
                    isinstance(n, ast.BinOp) and p._is_c(n) and p.kind(n) == "int"
                    or isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name)
                    and p.env.get(n.target.id) == "long")
            )
            return ints + sum(
                2 if p._c_function(n) or p._power_in_c(n) else 1 for n, _ in p.nodes
                if isinstance(n, (ast.BinOp, ast.Call)) and p.kind(n) == "float"
                and (isinstance(n, ast.BinOp) or p._c_function(n)) and p._is_c(n)
            )

        base = _FunctionProver(
            self.owner, FunctionFacts(self.node, self.facts.qual),
            original=self.node is self.facts.node)
        base.facts.shadow = set(self.facts.shadow)
        base.prove()
        loops = any(isinstance(n, (ast.For, ast.While)) for n, _ in prover.nodes)
        return score(prover) >= score(base) + (2 if loops else 4)
