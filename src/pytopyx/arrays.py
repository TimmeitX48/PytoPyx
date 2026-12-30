"""Functions that calculate with numpy arrays they get as arguments.

Nothing is known about an argument, so such a function gets one more body
(like the one of :class:`~pytopyx.prover._Specializer`).  It runs if the
arguments turn out to be ordinary ``float64``/``int64`` arrays with the number
of dimensions the code uses; any other call takes the ordinary body.  There are
more such bodies for ``float32`` and ``int32``, see :data:`VARIANTS`.

In that body ``a[i, j]`` goes through a typed memoryview of the same memory.
Whatever else happens to the array uses the array object itself.

An element of an array is not a ``float``: it is a ``numpy.float64``, and so is
everything calculated from it.  That shows when the number leaves C (its type)
and when it is divided by zero (``inf`` instead of an exception).  Four kinds
keep track of it:

``npf``   a C double that is a ``numpy.float64`` in Python;
``real``  a ``float`` or a ``numpy.float64``: ``s = 0.0`` before a loop that
          does ``s += a[i]``;
``num``   the same, or a small ``int``: the loop started with ``s = 0``;
``npi``   a C ``long long`` that is a ``numpy.int64``.

``npf4``, ``real4``, ``num4`` and ``npi4`` are the same for ``numpy.float32``
and ``numpy.int32``.  A Python number takes the type of such a number since
numpy 2: ``x + 0.1`` is rounded to ``float32`` if *x* is one, so with older
versions these bodies do not run.

Next to a ``real`` or ``num`` variable lives a C variable, its *tag*, which
tells what it holds.  :class:`_Lower` turns a number into the right object
wherever Python needs one.  The only thing lost are numpy's RuntimeWarnings.
"""

from __future__ import annotations

import ast
import copy
from typing import Dict, List, Optional, Set, Tuple

from .dense import make_twin, prove
from .libm import MAX_EXPONENT, NUMPY_POWER, NUMPY_POWER4, PREFIX
from .prover import (
    CHECKS,
    _CTYPE,
    _MATH_FLOAT,
    _REASON,
    MAX_EXACT,
    SMALL,
    UNKNOWN,
    FastBody,
    FunctionFacts,
    _all_names,
    _args_of,
    _FunctionProver,
    _Rename,
    _Specializer,
    const_int,
    copy_tree,
)

#: Marker calls, printed as C casts by the generator.
CASTS = {
    "__ptp_double__": "<double>", "__ptp_float__": "<float>",
    "__ptp_int64__": "<long long>", "__ptp_int32__": "<int>",
}

#: C-level kind of what the helpers return, see ``Boxer.ckind``.
HELPERS = {
    **{f: "double" for f in (
        "_ptp_div", "_ptp_fdiv", "_ptp_mod", "_ptp_abs", "__ptp_double__",
        "_ptp_div4", "_ptp_mod4", "_ptp_abs4", "__ptp_float__", "_ptp_as4",
        "_ptp_radd4", "_ptp_rsub4", "_ptp_rmul4", "_ptp_rdiv4", "_ptp_rmod4",
    )},
    **{f: "int" for f in (
        "_ptp_iadd", "_ptp_isub", "_ptp_imul", "__ptp_int64__",
        "_ptp_iadd4", "_ptp_isub4", "_ptp_imul4", "__ptp_int32__",
        "_ptp_weak4", "_ptp_weak4_object", "_ptp_store4", "_ptp_store4_int64",
        "_ptp_store4_object",
    )},
}

#: Printed once at the top of a module that needs it.
SUPPORT = '''\
cimport cython as _ptp_cython
cdef extern from *:
    """
    #include <math.h>
    static CYTHON_INLINE double _ptp_div(double a, double b) { return a / b; }
    static CYTHON_INLINE double _ptp_abs(double a) { return fabs(a); }
    static CYTHON_INLINE double _ptp_mod(double a, double b) {
        double m = fmod(a, b);
        if (m) { if ((b < 0) != (m < 0)) m += b; }
        else m = copysign(0.0, b);
        return m;
    }
    static CYTHON_INLINE PY_LONG_LONG _ptp_iadd(PY_LONG_LONG a, PY_LONG_LONG b) {
        return (PY_LONG_LONG)((unsigned PY_LONG_LONG)a + (unsigned PY_LONG_LONG)b);
    }
    static CYTHON_INLINE PY_LONG_LONG _ptp_isub(PY_LONG_LONG a, PY_LONG_LONG b) {
        return (PY_LONG_LONG)((unsigned PY_LONG_LONG)a - (unsigned PY_LONG_LONG)b);
    }
    static CYTHON_INLINE PY_LONG_LONG _ptp_imul(PY_LONG_LONG a, PY_LONG_LONG b) {
        return (PY_LONG_LONG)((unsigned PY_LONG_LONG)a * (unsigned PY_LONG_LONG)b);
    }
    static CYTHON_INLINE int _ptp_tag(int a, int b) { return a == 1 || b == 1; }
    """
    double _ptp_div(double, double) noexcept
    double _ptp_abs(double) noexcept
    double _ptp_mod(double, double) noexcept
    long long _ptp_iadd(long long, long long) noexcept
    long long _ptp_isub(long long, long long) noexcept
    long long _ptp_imul(long long, long long) noexcept
    int _ptp_tag(int, int) noexcept

cdef object _ptp_ndarray = None
cdef object _ptp_np_float64 = None
cdef object _ptp_np_int64 = None

cdef bint _ptp_is_array(
    object a, str kind, int ndim, Py_ssize_t cols, bint write, int size=8
) except -1:
    """Is *a* a plain array of numbers of *size* bytes with the wanted shape?"""
    global _ptp_ndarray, _ptp_np_float64, _ptp_np_int64
    if _ptp_ndarray is None:
        import sys
        numpy = sys.modules.get("numpy")
        if getattr(numpy, "ndarray", None) is None or getattr(numpy, "int64", None) is None:
            return False
        _ptp_np_float64 = numpy.float64
        _ptp_np_int64 = numpy.int64
        _ptp_ndarray = numpy.ndarray
    if type(a) is not _ptp_ndarray or a.ndim != ndim:
        return False
    dtype = a.dtype
    if dtype.kind != kind or dtype.itemsize != size or not dtype.isnative:
        return False
    flags = a.flags
    if not flags.aligned or (write and not flags.writeable):
        return False
    return cols < 0 or a.shape[1] == cols

cdef bint _ptp_is_small(object a) except -1:
    """Can products of the dimensions of *a* be calculated in 64 bits?"""
    for n in a.shape:
        if n > 2147483647:
            return False
    return True

cdef bint _ptp_is_dense(object a) except -1:
    """Is *a* contiguous (and not huge)?"""
    return a.flags.c_contiguous and _ptp_is_small(a)

cdef double _ptp_fdiv(double a, double b, int tag) except? -1:
    """Division of numbers that are numpy's only if *tag* is 1."""
    if b == 0 and tag != 1:
        raise ZeroDivisionError("float division by zero")
    return _ptp_div(a, b)

cdef object _ptp_float64(double x):
    return _ptp_np_float64(x)

cdef object _ptp_int64(long long x):
    return _ptp_np_int64(x)

cdef object _ptp_number(double x, int tag):
    return _ptp_np_float64(x) if tag == 1 else int(x) if tag == 2 else x
'''

#: Added if there is a body for float32 or int32.
SUPPORT4 = '''
cdef extern from *:
    """
    #define _PTP_TAG4(name, op) \\
        static CYTHON_INLINE double name(double a, double b, int tag) { \\
            return tag == 1 ? (double)((float)a op (float)b) : a op b; }
    static CYTHON_INLINE double _ptp_as4(double a, int tag) {
        return tag == 1 ? (double)(float)a : a;
    }
    _PTP_TAG4(_ptp_radd4, +)
    _PTP_TAG4(_ptp_rsub4, -)
    _PTP_TAG4(_ptp_rmul4, *)
    _PTP_TAG4(_ptp_cdiv4, /)
    static CYTHON_INLINE float _ptp_div4(float a, float b) { return a / b; }
    static CYTHON_INLINE float _ptp_abs4(float a) { return (float)fabs(a); }
    static CYTHON_INLINE float _ptp_mod4(float a, float b) {
        float m = (float)fmod(a, b);
        if (m) { if ((b < 0) != (m < 0)) m += b; }
        else m = (float)copysign(0.0, b);
        return m;
    }
    static CYTHON_INLINE double _ptp_rmod4(double a, double b, int t) {
        return t == 1 ? (double)_ptp_mod4((float)a, (float)b) : _ptp_mod(a, b);
    }
    static CYTHON_INLINE int _ptp_iadd4(int a, int b) { return (int)((unsigned)a + (unsigned)b); }
    static CYTHON_INLINE int _ptp_isub4(int a, int b) { return (int)((unsigned)a - (unsigned)b); }
    static CYTHON_INLINE int _ptp_imul4(int a, int b) { return (int)((unsigned)a * (unsigned)b); }
    """
    double _ptp_as4(double, int) noexcept
    double _ptp_radd4(double, double, int) noexcept
    double _ptp_rsub4(double, double, int) noexcept
    double _ptp_rmul4(double, double, int) noexcept
    double _ptp_cdiv4(double, double, int) noexcept
    double _ptp_rmod4(double, double, int) noexcept
    float _ptp_div4(float, float) noexcept
    float _ptp_abs4(float) noexcept
    float _ptp_mod4(float, float) noexcept
    int _ptp_iadd4(int, int) noexcept
    int _ptp_isub4(int, int) noexcept
    int _ptp_imul4(int, int) noexcept

cdef object _ptp_np_float32 = None
cdef object _ptp_np_int32 = None
cdef object _ptp_one_int32 = None
cdef int _ptp_numpy2 = -1

cdef bint _ptp_is_weak() except -1:
    """Do Python numbers take the type of the numpy number (numpy 2)?"""
    global _ptp_numpy2, _ptp_np_float32, _ptp_np_int32, _ptp_one_int32
    if _ptp_numpy2 < 0:
        import sys
        numpy = sys.modules["numpy"]
        _ptp_np_float32 = numpy.float32
        _ptp_np_int32 = numpy.int32
        _ptp_one_int32 = numpy.zeros(1, _ptp_np_int32)
        _ptp_numpy2 = type(_ptp_np_float32(1) + 0.5) is _ptp_np_float32
    return _ptp_numpy2

cdef double _ptp_rdiv4(double a, double b, int tag) except? -1:
    """Division of numbers that are numpy's only if *tag* is 1."""
    if b == 0 and tag != 1:
        raise ZeroDivisionError("float division by zero")
    return _ptp_cdiv4(a, b, tag)

cdef int _ptp_weak4_object(object x) except? -1:
    """A Python int next to an int32; numpy raises if it does not fit."""
    if type(x) is int and -2147483648 <= x <= 2147483647:
        return x
    return _ptp_np_int32(0) + x

cdef inline int _ptp_weak4(long long x) except? -1:
    return <int>x if -2147483648 <= x <= 2147483647 else _ptp_weak4_object(x)

cdef int _ptp_store4_object(object x) except? -1:
    """What an element of an int32 array becomes; numpy raises here as well."""
    if type(x) is int and -2147483648 <= x <= 2147483647:
        return x
    _ptp_one_int32[0] = x
    return _ptp_one_int32[0]

cdef inline int _ptp_store4(long long x) except? -1:
    return <int>x if -2147483648 <= x <= 2147483647 else _ptp_store4_object(x)

cdef inline int _ptp_store4_int64(long long x) except? -1:
    if -2147483648 <= x <= 2147483647:
        return <int>x
    return _ptp_store4_object(_ptp_np_int64(x))

cdef object _ptp_float32(float x):
    return _ptp_np_float32(x)

cdef object _ptp_int32(int x):
    return _ptp_np_int32(x)

cdef object _ptp_number4(double x, int tag):
    return _ptp_np_float32(x) if tag == 1 else int(x) if tag == 2 else x
'''

MAX_NDIM = 4
#: functions that call no Python code when they get numbers and arrays.
_PURE_BUILTINS = frozenset("len range min max abs float int bool round".split())
_NUMPY_CALLS = frozenset(
    "zeros ones empty full zeros_like ones_like empty_like float64 float32 int64 int32".split()
)
#: kinds of array views: ``w`` may be written, ``c`` is read-only.
_VIEWS: Dict[str, Tuple[str, int]] = {}
#: element type -> kind of an element, C type, name in numpy.
_ELEMENTS = {
    "f": ("npf", "double", "float64"),
    "i": ("npi", "long long", "int64"),
    "s": ("npf4", "float", "float32"),
    "j": ("npi4", "int", "int32"),
}
#: Bodies to build: suffix of the C variables, element types instead of f and i.
VARIANTS = (
    ("__a", {}),
    ("__a32", {"f": "s", "i": "j"}),
    ("__af", {"f": "s"}),
    ("__ai", {"i": "j"}),
)
for _n in range(1, MAX_NDIM + 1):
    for _e, (_, _c, _name) in _ELEMENTS.items():
        for _w, _const in (("w", ""), ("c", "const ")):
            _k = f"{_w}{_e}{_n}"
            _VIEWS[_k] = _e, _n
            _CTYPE[_k] = f"{_const}{_c}[{', '.join(':' * _n)}]"
            _REASON[_k] = f"{_n}-D {_name} array"
            _CTYPE["d" + _k] = _CTYPE[_k][:-2] + "::1]"
            _REASON["d" + _k] = "contiguous " + _REASON[_k]
_CTYPE.update(
    npf="double", real="double", num="double", npi="long long",
    npf4="float", real4="double", num4="double", npi4="int",
)
_REASON.update(
    npf="every assigned value is a numpy float64",
    real="every assigned value is a float or a numpy float64",
    num="every assigned value is a float, a numpy float64 or a small int",
    npi="every assigned value is a numpy int64",
    npf4="every assigned value is a numpy float32",
    real4="every assigned value is a float or a numpy float32",
    num4="every assigned value is a float, a numpy float32 or a small int",
    npi4="every assigned value is a numpy int32",
)

_FLOAT32 = frozenset({"npf4", "real4", "num4"})
_TAGGED = frozenset({"real", "num", "real4", "num4"})
_INTS = frozenset({"npi", "npi4"})
_NP = frozenset({"npf"}) | _FLOAT32 | _TAGGED | _INTS
_NUMBERS = _NP | {"float", "int", "index"}
_ARITH = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod)
_ORDER = (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)


def _subscript_parts(node: ast.Subscript) -> List[ast.expr]:
    return node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]


def _pairs(node: ast.Assign) -> Optional[List[Tuple[ast.expr, ast.expr]]]:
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


def _nonzero(node: ast.expr) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    return isinstance(node, ast.Constant) and type(node.value) in (int, float) and node.value != 0


class _Stored(ast.expr):
    """What a name gets from a tuple that was stored in a list: the object of
    *value*, as calculated some time before."""

    _fields = ("value",)


#: functions of ``heapq`` and methods of a list -> possible numbers of arguments.
_HEAP_CALLS = {"heappush": (2,), "heappop": (1,), "heapify": (1,)}
_LIST_CALLS = {"append": (1,), "pop": (0, 1), "clear": (0,)}


def _tuple_of(node: ast.AST, size: Optional[int] = None) -> bool:
    return (
        isinstance(node, ast.Tuple) and size in (None, len(node.elts))
        and not any(isinstance(e, ast.Starred) for e in node.elts)
    )


class _ArrayProver(_FunctionProver):
    """Knows views of arrays and the numbers that come out of them."""

    CHARS = False

    def __init__(self, owner, facts, checked=None, exact=None, opaque=()) -> None:
        super().__init__(owner, facts, checked, exact)
        #: local names that stay objects.
        self.opaque = set(opaque)

    def _collect(self) -> None:
        super()._collect()
        for n, _ in self.nodes:
            if isinstance(n, ast.Assign):
                for t, v in _pairs(n) or ():
                    if isinstance(t, ast.Name):
                        self.bindings[t.id].remove(None)
                        self._bind(t.id, v)
            elif isinstance(n, ast.NamedExpr):
                self._bind(n.target.id, None)
        for n, _ in self.nodes:
            if isinstance(n, ast.For):
                self._constant_rows(n)
        for name in list(self.bindings):
            self._queue(name)
        for name in (*self.opaque, *self.exact):
            if name in self.bindings:
                self._bind(name, None)

    def _unpack(self, targets: List[ast.expr], values: List[List[ast.AST]]) -> None:
        for t, column in zip(targets, values):
            self.bindings[t.id].remove(None)
            for v in column:
                self._bind(t.id, v)

    def _constant_rows(self, loop: ast.For) -> None:
        """``for dx, dy in ((1, 0), (0, 1)):``"""
        t, rows = loop.target, loop.iter
        if (
            isinstance(t, ast.Tuple) and all(isinstance(e, ast.Name) for e in t.elts)
            and isinstance(rows, (ast.Tuple, ast.List)) and rows.elts
            and all(_tuple_of(r, len(t.elts)) for r in rows.elts)
            and all(const_int(e) is not None for r in rows.elts for e in r.elts)
        ):
            self._unpack(t.elts, [list(column) for column in zip(*(r.elts for r in rows.elts))])

    def _queue(self, name: str) -> None:
        """``f, x, y = heappop(queue)``: if the list never leaves the function
        and only gets tuples written out there, these are their elements."""
        rows: List[ast.AST] = []
        for v in self.bindings[name]:
            if not isinstance(v, ast.List):
                return
            rows += v.elts
        if name in self.captured or name in {a.arg for a in _args_of(self.node)}:
            return
        popped = []
        for use in self._loads(name):
            p = self.parent.get(id(use))
            if isinstance(p, ast.Attribute) and p.value is use:
                p = self.parent.get(id(p))
            if isinstance(p, ast.Call):
                called = self._list_call(p, use)
                if called in ("heappush", "append"):
                    rows.append(p.args[-1])
                elif called in ("heappop", "pop"):
                    popped.append(self.parent.get(id(p)))
                elif not called:
                    return
                continue
            child = use
            if isinstance(p, (ast.BoolOp, ast.UnaryOp)):
                child, p = p, self.parent.get(id(p))
            if not isinstance(p, (ast.While, ast.If)) or p.test is not child:
                return
        if not rows or not _tuple_of(rows[0]):
            return
        size = len(rows[0].elts)
        if not all(_tuple_of(r, size) for r in rows):
            return
        for s in popped:
            if isinstance(s, ast.Assign) and len(s.targets) == 1:
                t = s.targets[0]
                if _tuple_of(t, size) and all(isinstance(e, ast.Name) for e in t.elts):
                    self._unpack(t.elts, [
                        [_Stored(e) for e in column] for column in zip(*(r.elts for r in rows))])

    def _list_call(self, call: ast.Call, use: ast.Name) -> Optional[str]:
        """Name of the harmless function *call* applies to the list *use*."""
        f, owner = call.func, self.owner
        if call.keywords or any(isinstance(a, ast.Starred) for a in call.args):
            return None

        def is_global(name: str) -> bool:
            return name not in self.bindings and name not in self.facts.shadow and (
                name not in {a.arg for a in _args_of(self.node)})

        if isinstance(f, ast.Attribute) and f.value is use:
            name, table = f.attr, _LIST_CALLS
        else:
            if not call.args or call.args[0] is not use or any(a is use for a in call.args[1:]):
                return None
            name, table = None, _HEAP_CALLS
            if isinstance(f, ast.Name) and is_global(f.id):
                if f.id == "len" and owner.is_builtin("len"):
                    return "len"
                name = owner.heapq_direct.get(f.id)
            elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                if f.value.id in owner.heapq_names and is_global(f.value.id):
                    name = f.attr
        return name if len(call.args) in table.get(name, ()) else None

    # -- kinds ------------------------------------------------------------
    def _solve(self, banned: Set[str], typed_params: Set[str]) -> None:
        env = self.env = {n: None for n in self.bindings}
        for n in sorted(typed_params):
            env[n] = self.checked.get(n, "float")
        for n in banned:
            env[n] = UNKNOWN
        changed = True
        while changed:
            changed = False
            for name, values in self.bindings.items():
                kind = env[name]
                if kind == UNKNOWN:
                    continue
                for v in values:
                    if isinstance(v, ast.For):
                        k = self._range_kind(v)
                    elif const_int(v) is not None and abs(const_int(v)) <= MAX_EXACT:
                        k = "cint"
                    else:
                        k = self.kind(v)
                    kind = self._join(kind, k)
                if kind != env[name]:
                    env[name] = kind
                    changed = True
        for name, kind in env.items():
            if kind is None:
                env[name] = UNKNOWN
            elif kind == "cint":
                env[name] = "int"

    @staticmethod
    def _join(a: Optional[str], b: Optional[str]) -> Optional[str]:
        if a is None:
            return b
        if b is None or a == b:
            return a
        both = {a, b}
        if both == {"cint", "int"}:
            return "int"
        if both <= {"cint", "float", "npf", "real", "num"}:
            return "num" if both & {"cint", "num"} else "real"
        if both <= {"cint", "float", *_FLOAT32}:
            return "num4" if both & {"cint", "num4"} else "real4"
        return UNKNOWN

    def kind(self, node: ast.AST) -> Optional[str]:
        if isinstance(node, _Stored):
            k = self.kind(node.value)
            return k if k is None else "int" if k in ("int", "index") else UNKNOWN
        if isinstance(node, ast.Name) and node.id not in self.exact:
            if self.env.get(node.id) == "cint":
                return "int"
        elif isinstance(node, ast.BinOp):
            a, b = self.kind(node.left), self.kind(node.right)
            if a in _NP or b in _NP:
                if a is None or b is None:
                    return None
                return self._np_binop(a, node.op, b, node.right)
        elif isinstance(node, ast.UnaryOp) and not isinstance(node.op, ast.Not):
            k = self.kind(node.operand)
            if k in _NP:
                plain = isinstance(node.op, (ast.USub, ast.UAdd))
                return k if plain and k in ("npf", "real", "npf4", "real4") else UNKNOWN
        elif isinstance(node, ast.IfExp):
            k = super().kind(node)
            return UNKNOWN if k in _TAGGED else k
        elif isinstance(node, (ast.BoolOp, ast.NamedExpr)):
            k = super().kind(node)
            return UNKNOWN if k in _NP else k
        elif isinstance(node, ast.Subscript):
            base = self.kind(node.value)
            if base in _VIEWS:
                elem, ndim = _VIEWS[base]
                if self._full_index(node, ndim):
                    return _ELEMENTS[elem][0]
                unknown = any(self.kind(p) is None for p in _subscript_parts(node))
                return None if unknown else UNKNOWN
        elif isinstance(node, ast.Call):
            f = node.func
            if (
                isinstance(f, ast.Name) and f.id in ("abs", "min", "max")
                and self._builtin(f.id) and not node.keywords and node.args
                and not any(isinstance(a, ast.Starred) for a in node.args)
            ):
                kinds = {self.kind(a) for a in node.args}
                if kinds & _NP:
                    if f.id == "abs":
                        return next(iter(kinds & {"npf", "real", "npf4", "real4"}), UNKNOWN)
                    if None in kinds:
                        return None
                    same = kinds in ({"npf"}, {"npf4"}) and len(node.args) > 1
                    return kinds.pop() if same else UNKNOWN
        return super().kind(node)

    @staticmethod
    def _np_binop(a: str, op: ast.operator, b: str, right: ast.expr) -> str:
        both = {a, b}
        if isinstance(op, ast.Pow) and a in ("npf", "npf4"):
            n = const_int(right)
            return a if n is not None and 0 <= n <= MAX_EXPONENT else UNKNOWN
        if not isinstance(op, _ARITH) or not both <= _NUMBERS:
            return UNKNOWN
        if both & _INTS:
            if both <= {*_INTS, "int", "index"}:
                if isinstance(op, ast.Div):
                    return "npf"
                if isinstance(op, ast.Mod):
                    return UNKNOWN
                return "npi" if "npi" in both else "npi4"
            return UNKNOWN if both & {"num", "num4"} else "npf"
        if "npf" in both:
            return "npf"
        if both & _FLOAT32:
            if both & {"real", "num"}:
                return UNKNOWN
            if "npf4" in both:
                return "npf4"
            if isinstance(op, ast.Mod) and not _nonzero(right):
                return UNKNOWN
            real = both & {"real4", "float"} or isinstance(op, ast.Div)
            return "real4" if real else UNKNOWN
        if isinstance(op, ast.Mod) and not _nonzero(right):
            return UNKNOWN
        if "real" in both or "float" in both:
            return "real"
        return "real" if isinstance(op, ast.Div) else UNKNOWN

    def _repeatable(self, node: ast.Subscript) -> bool:
        """May the index be evaluated twice?"""
        def pure(n: ast.AST) -> bool:
            if isinstance(n, ast.Call):
                return isinstance(n.func, ast.Name) and self._builtin(n.func.id) and (
                    n.func.id in ("len", "min", "max", "abs")
                    and self.bounds_of(n) is not None
                )
            if isinstance(n, ast.Attribute):
                return n.attr == "shape" and self.kind(n.value) in _VIEWS
            if isinstance(n, ast.Subscript):
                return self.kind(n) in _NP or self._shape_of_buffer(n)
            return not isinstance(n, (ast.NamedExpr, ast.Await))

        return all(pure(n) for p in _subscript_parts(node) for n in ast.walk(p))

    def _full_index(self, node: ast.Subscript, ndim: int) -> bool:
        parts = _subscript_parts(node)
        return len(parts) == ndim and all(self._int_like(p) for p in parts)

    def _int_like(self, node: ast.AST) -> bool:
        k = self.kind(node)
        if k in ("int", "index") or k in _INTS:
            return True
        if k in _NUMBERS or k in _CTYPE:
            return False
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Pow)):
            return False
        return super()._int_like(node)

    def _shape_of_buffer(self, node: ast.Subscript) -> bool:
        v = node.value
        return (
            isinstance(v, ast.Attribute) and v.attr == "shape"
            and self.kind(v.value) in _VIEWS and const_int(node.slice) is not None
        )

    def _numpy_kind(self, call: ast.Call) -> Optional[str]:
        """Constructors that certainly make an array of 8-byte numbers."""
        f, resolver = call.func, self.owner.resolver
        if resolver is None or any(isinstance(a, ast.Starred) for a in call.args):
            return UNKNOWN
        if isinstance(f, ast.Attribute):
            if f.attr == "copy" and not call.args and not call.keywords:
                k = self.kind(f.value)
                return "w" + k[1:] if k in _VIEWS else UNKNOWN
            if not isinstance(f.value, ast.Name) or f.value.id in self.facts.shadow:
                return UNKNOWN
            if not resolver.is_numpy_module(f.value.id):
                return UNKNOWN
            name = f.attr
        elif isinstance(f, ast.Name) and f.id not in self.facts.shadow:
            name = resolver.numpy_direct_name(f.id)
        else:
            return UNKNOWN
        args = list(call.args)
        dtype = None
        for kw in call.keywords:
            if kw.arg != "dtype":
                return UNKNOWN
            dtype = kw.value
        if name in ("zeros_like", "ones_like", "empty_like") and len(args) == 1:
            k = self.kind(args[0])
            return "w" + k[1:] if k in _VIEWS and dtype is None else UNKNOWN
        if name in ("zeros", "ones", "empty") and len(args) == 2 and dtype is None:
            dtype = args.pop()
        elem = "f"
        if dtype is not None and not self._is_float64(dtype):
            names = {name: e for e, (_, _, name) in _ELEMENTS.items()}
            elem = names.get(getattr(dtype, "attr", ""), "")
            if not elem:
                return UNKNOWN
        if name in ("zeros", "ones", "empty") and len(args) == 1:
            return self._shape_kind(args[0], elem)
        if name == "full" and len(args) == 2:
            if dtype is None and self.kind(args[1]) not in ("float", "npf"):
                return UNKNOWN
            return self._shape_kind(args[0], elem)
        return UNKNOWN

    def _shape_kind(self, shape: ast.AST, elem: str = "f") -> Optional[str]:
        parts = shape.elts if isinstance(shape, (ast.Tuple, ast.List)) else [shape]
        if 1 <= len(parts) <= MAX_NDIM and all(self._int_like(p) for p in parts):
            return f"w{elem}{len(parts)}"
        return None if any(self.kind(p) is None for p in parts) else UNKNOWN

    # -- uses ---------------------------------------------------------------
    def _uses_ok(self, name: str) -> bool:
        return self.env[name] in _VIEWS or super()._uses_ok(name)

    def is_view(self, node: ast.AST) -> bool:
        """Is *node* an array variable of the C code?"""
        return (
            isinstance(node, ast.Name) and node.id not in self.exact
            and self.env.get(node.id) in _VIEWS
        )

    def _is_c(self, node: ast.AST) -> bool:
        k = self.kind(node)
        if k in _NP:
            return not isinstance(node, ast.Subscript) or self.is_view(node.value)
        if isinstance(node, ast.Subscript):
            return self._shape_of_buffer(node) and self.is_view(node.value.value)
        return super()._is_c(node)

    def in_c(self, use: ast.AST) -> bool:
        child, parent = use, self.parent.get(id(use))
        while (
            isinstance(parent, ast.UnaryOp) and isinstance(parent.op, (ast.USub, ast.UAdd))
            or isinstance(parent, ast.BinOp) and isinstance(parent.op, (ast.Add, ast.Sub))
            and self._is_c(parent.left) and self._is_c(parent.right)
            or isinstance(parent, (ast.BinOp, ast.Call)) and self._int_in_c(parent)
        ) and self.kind(parent) not in _NP:
            child, parent = parent, self.parent.get(id(parent))
        if isinstance(parent, ast.expr) and self.kind(parent) in _NP:
            return not isinstance(parent, ast.Subscript) or self.is_view(parent.value)
        if isinstance(parent, ast.Tuple):
            g = self.parent.get(id(parent))
            if isinstance(g, ast.Subscript) and g.slice is parent:
                return self.is_view(g.value)
            if isinstance(g, ast.Assign):
                return any(v is child and self._c_target(t) for t, v in _pairs(g) or ())
        if isinstance(parent, ast.Subscript) and parent.slice is child:
            if self.kind(parent.value) in _VIEWS:
                return self.is_view(parent.value)
        if isinstance(parent, ast.Compare) and self.compares_in_c(parent):
            return True
        if isinstance(parent, ast.Assign) and parent.value is child:
            return all(self._c_target(t) for t in parent.targets)
        if isinstance(parent, ast.AugAssign) and parent.value is child:
            return self._c_target(parent.target)
        return super().in_c(use)

    def _c_target(self, t: ast.expr) -> bool:
        if isinstance(t, ast.Subscript):
            return self.is_view(t.value)
        return isinstance(t, ast.Name) and self.env.get(t.id) in _NP | {"float", "long"}

    def compares_in_c(self, node: ast.Compare) -> bool:
        """Only the truth of such a comparison may be used."""
        parts = [node.left, *node.comparators]
        kinds = {self.kind(p) for p in parts}
        if not kinds & _NP or not kinds <= _NUMBERS:
            return False
        if kinds & {"real", "num", "float", *_FLOAT32} and not all(
            self._exact(p) for p in parts if self.kind(p) == "int"
        ):
            return False  # a float is not rounded for a comparison
        if kinds & _FLOAT32 and (
            # What a number is rounded to depends on the one next to it.
            kinds & {"real", "num"}
            or not all(self.kind(p) in ("npf4", "npf", *_INTS) for p in parts[1:-1])
        ):
            return False
        return all(isinstance(op, _ORDER) for op in node.ops)

    def array_use_ok(self, use: ast.Name) -> bool:
        """Can the view of the array serve this use?"""
        elem, ndim = _VIEWS[self.env[use.id]]
        p = self.parent.get(id(use))
        if isinstance(p, ast.Call):
            return self._builtin("len")
        if isinstance(p, ast.Attribute):
            g = self.parent.get(id(p))
            return 0 <= const_int(g.slice) < ndim
        if not self._full_index(p, ndim):
            return False
        if isinstance(p.ctx, ast.Load):
            return True
        g = self.parent.get(id(p))
        if isinstance(g, ast.AugAssign):
            k = self.kind(g.value)
            if k is None or not isinstance(g.op, _ARITH):
                return False
            got = self._np_binop(_ELEMENTS[elem][0], g.op, k, g.value)
            plain = elem in "fs" and not isinstance(g.op, (ast.Div, ast.Mod))
            fits = ("npf", "npf4") if elem in "fs" else _INTS
            return got in fits and (plain or self._repeatable(p))
        value = None
        if isinstance(g, ast.Assign):
            value = g.value
        elif isinstance(g, (ast.Tuple, ast.List)):
            a = self.parent.get(id(g))
            if isinstance(a, ast.Assign):
                value = next((v for t, v in _pairs(a) or () if t is p), None)
        k = value is not None and self.kind(value)
        return k in (_NUMBERS if elem in "fs" else ("int", "index", *_INTS))


class ArraySpecializer(_Specializer):
    """Builds the body for array arguments, if it is worth having."""

    prover_class = _ArrayProver

    def build(self) -> List[FastBody]:
        """The bodies for :data:`VARIANTS`."""
        out: List[FastBody] = []
        self.done = out
        if not self._possible() or not any(
            isinstance(n, (ast.For, ast.While)) for n, _ in self.base.nodes
        ):
            return out
        self.base._collect()
        self._guess_all()
        if not self.arrays:
            return out
        for suffix, elements in VARIANTS:
            self.suffix, self.elements = suffix, elements
            body = self._build(self.constants) if self.constants else None
            if body is None:
                body = self._build({})
            if body is not None and self._is_new(body):
                out.append(body)
        return out

    def _is_new(self, body: FastBody) -> bool:
        """Does it have arrays of all types that make its variant?"""
        views = [k[1] for c, _ in body.checks.values() for k in [body.facts.kinds[c]]
                 if k in _VIEWS]
        return all(e in views for e in self.elements.values())

    def _guess_all(self) -> None:
        """What the arguments and the module variables used here may be."""
        base, facts = self.base, self.facts
        self.arrays: Dict[str, Tuple[str, int]] = {}
        self.scalars: Dict[str, str] = {}
        self.constants: Dict[str, str] = {}
        a = self.node.args
        for p in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
            if p.arg in base.captured or p.arg in facts.typed_args:
                continue
            guess = self._guess_array(p.arg)
            if guess is not None:
                self.arrays[p.arg] = guess
                continue
            scalar = self._guess(p)
            if scalar is not None:
                self.scalars[p.arg] = scalar
        params = {p.arg for p in _args_of(self.node)}
        taken = params | set(base.bindings) | base.captured | facts.shadow
        constants = {
            n.id: self.owner.constants[n.id] for n, _ in base.nodes
            if isinstance(n, ast.Name) and n.id in self.owner.constants and n.id not in taken
        }
        if constants and base._builtin("globals") and self._sealed(params):
            self.constants = constants

    def _sealed(self, params: Set[str]) -> bool:
        """Can nothing the function does change a variable of the module?

        True if it only calls builtins and functions of math and numpy that
        run no other Python code."""
        owner, base = self.owner, self.base
        resolver = owner.resolver
        local = params | set(base.bindings) | self.facts.shadow | {
            n.id for n in ast.walk(ast.Module(self.node.body, []))
            if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load)
        }

        def module(node: ast.AST) -> bool:
            return isinstance(node, ast.Name) and node.id not in local and (
                node.id in owner.math_names
                or resolver is not None and resolver.is_numpy_module(node.id)
            )

        def known(name: str) -> bool:
            """A function or a number that is not a variable of the function."""
            if name in owner.constants or name in owner.math_direct:
                return True
            if resolver is not None and resolver.numpy_direct_name(name) in _NUMPY_CALLS:
                return True
            return name in _PURE_BUILTINS and owner.is_builtin(name)

        for n in ast.walk(ast.Module(self.node.body, [])):
            if isinstance(n, ast.Name):
                if not (n.id in local or known(n.id) or module(n)):
                    return False
            elif isinstance(n, ast.Attribute):
                if not isinstance(n.ctx, ast.Load) or not (
                    module(n.value) or n.attr in ("shape", "size", "ndim", "copy")
                ):
                    return False
            elif isinstance(n, ast.Call):
                f = n.func
                if isinstance(f, ast.Name):
                    if f.id in local:
                        return False
                elif not isinstance(f, ast.Attribute) or not (
                    f.attr == "copy" or module(f.value) and (
                        f.value.id in owner.math_names or f.attr in _NUMPY_CALLS)
                ):
                    return False
            elif isinstance(n, (
                ast.With, ast.Try, ast.Import, ast.ImportFrom, ast.JoinedStr, ast.Raise,
            )):
                return False
        return True

    def _build(self, constants: Dict[str, str]) -> Optional[FastBody]:
        if not {e for e, _ in self.arrays.values()} >= self.elements.keys():
            return None
        arrays = {n: (self.elements.get(e, e), d) for n, (e, d) in self.arrays.items()}
        wanted = {**self.scalars, **constants}
        params = {p.arg for p in _args_of(self.node)} - self.facts.typed_args.keys()
        opaque: Set[str] = set()
        self.small = False
        while arrays:
            if constants and not params <= {*arrays, *wanted}:
                return None  # an argument of any type may run any code
            done = self._attempt(arrays, wanted, opaque)
            if isinstance(done, FastBody):
                return done
            if not done:
                return None
            for name in done:
                if name in arrays:
                    del arrays[name]
                elif name in wanted:
                    del wanted[name]
                else:
                    opaque.add(name)
        return None

    # -- guesses --------------------------------------------------------------
    def _guess_array(self, name: str) -> Optional[Tuple[str, int]]:
        """Element type and number of dimensions, judging by the indexes."""
        base = self.base
        if name in base.bindings:
            return None
        dims, single, rows, ints, floats = set(), 0, 0, False, False
        for n in base._loads(name):
            sub = base.parent.get(id(n))
            if not isinstance(sub, ast.Subscript) or sub.value is not n:
                continue
            parts = _subscript_parts(sub)
            if any(
                isinstance(p, ast.Constant) and type(p.value) is not int for p in parts
            ):
                return None
            if any(isinstance(p, (ast.Slice, ast.Starred)) for p in parts):
                continue
            if isinstance(sub.slice, ast.Tuple):
                dims.add(len(parts))
            else:
                single += 1
                rows += self._row_targets(base.parent.get(id(sub)), sub) is not None
                if isinstance(base.parent.get(id(sub)), ast.Subscript):
                    p = base.parent[id(sub)]
                    if p.value is sub:
                        continue
            i, f = self._evidence(sub)
            ints |= i
            floats |= f
        if len(dims) > 1 or not (dims or single):
            return None
        ndim = dims.pop() if dims else 2 if rows else 1
        if not 1 <= ndim <= MAX_NDIM:
            return None
        return "i" if ints and not floats else "f", ndim

    def _evidence(self, sub: ast.Subscript) -> Tuple[bool, bool]:
        """Does the use of an element look like an int, like a float?"""
        base = self.base
        p = base.parent.get(id(sub))

        def look(node) -> Tuple[bool, bool]:
            if const_int(node) is not None:
                return True, False
            return False, isinstance(node, ast.Constant) and type(node.value) is float

        if isinstance(p, ast.Assign) and any(t is sub for t in p.targets):
            return look(p.value)
        if isinstance(p, ast.AugAssign):
            return look(p.value if p.target is sub else sub)
        if isinstance(p, ast.Compare):
            seen = [look(x) for x in (p.left, *p.comparators)]
            return any(i for i, _ in seen), any(f for _, f in seen)
        if isinstance(p, ast.Subscript):
            return p.slice is sub, False
        if isinstance(p, ast.Tuple):
            g = base.parent.get(id(p))
            return isinstance(g, ast.Subscript) and g.slice is p, False
        if isinstance(p, ast.BinOp):
            i, f = look(p.right if p.left is sub else p.left)
            exact = isinstance(p.op, (ast.Add, ast.Sub, ast.BitAnd, ast.BitOr, ast.BitXor))
            return False, f or not (i and exact)
        return False, isinstance(p, ast.UnaryOp) and not isinstance(p.op, ast.Not)

    @staticmethod
    def _row_targets(stmt, sub) -> Optional[int]:
        """Number of names in ``x, y, z = p[i]``."""
        if (
            isinstance(stmt, ast.Assign) and stmt.value is sub and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], (ast.Tuple, ast.List))
            and len(stmt.targets[0].elts) > 1
            and all(isinstance(e, ast.Name) for e in stmt.targets[0].elts)
            and isinstance(sub.slice, (ast.Name, ast.Constant))
        ):
            return len(stmt.targets[0].elts)
        return None

    # -- the body ---------------------------------------------------------------
    def _template(self, arrays) -> Tuple[ast.AST, Dict[str, int], List[int]]:
        """Copy of the function with ``x, y = p[i]`` written out, the row
        lengths that takes, and the indexes that have to be ints."""
        node = copy_tree(self.node)
        cols: Dict[str, int] = {}
        index: List[ast.expr] = []
        for n in ast.walk(ast.Module(node.body, [])):
            v = getattr(n, "value", None)
            if (
                not isinstance(n, ast.Assign) or not isinstance(v, ast.Subscript)
                or not isinstance(v.value, ast.Name) or arrays.get(v.value.id, ("", 0))[1] != 2
            ):
                continue
            count = self._row_targets(n, v)
            name = v.value.id
            if count is None or cols.setdefault(name, count) != count:
                continue
            row = [
                ast.Subscript(
                    ast.Name(name, ast.Load()),
                    ast.Tuple([copy_tree(v.slice), ast.Constant(j)], ast.Load()),
                    ast.Load(),
                )
                for j in range(count)
            ]
            index.append(row[0])
            n.value = ast.copy_location(ast.Tuple(row, ast.Load()), v)
        for i, n in enumerate(ast.walk(ast.Module(node.body, []))):
            n._pid = i  # survives copying
        return node, cols, [n._pid for n in index]

    @staticmethod
    def _candidate(prover: _FunctionProver, use: ast.Name) -> bool:
        """Could a view serve this use of an array, by its form?"""
        p = prover.parent.get(id(use))
        if isinstance(p, ast.Subscript):
            return p.value is use and not any(
                isinstance(x, (ast.Slice, ast.Starred)) for x in _subscript_parts(p)
            )
        if isinstance(p, ast.Call):
            return (
                isinstance(p.func, ast.Name) and p.func.id == "len"
                and len(p.args) == 1 and p.args[0] is use
            )
        if isinstance(p, ast.Attribute) and p.attr == "shape":
            g = prover.parent.get(id(p))
            return (
                isinstance(g, ast.Subscript) and g.value is p
                and const_int(g.slice) is not None
            )
        return False

    def _attempt(self, arrays, wanted, opaque):
        """The finished body, or the names to do without (none: give up)."""
        used = _all_names(self.node) | set(self.facts.kinds)
        for fast in (self.facts.fast, *self.done):
            for body in (fast, fast and fast.twin):
                if body is not None:
                    used |= set(body.facts.kinds) | _all_names(body.node)
                    used |= set(body.tags)

        def unique(name: str) -> str:
            while name in used:
                name += "_"
            used.add(name)
            return name

        cname = {n: unique(n + self.suffix) for n in (*arrays, *wanted)}
        rebound = {n for n in wanted if n in self.base.bindings}
        template, cols, rows = self._template(arrays)

        # First with everything taken from C variables that looks possible.
        trial = copy_tree(template)
        plain = _FunctionProver(self.owner, FunctionFacts(trial, self.facts.qual))
        self._rename_where(plain, cname, lambda n: (
            n.id in wanted or self._candidate(plain, n)
        ))
        checked = {cname[n]: k for n, k in wanted.items()}
        checked.update({cname[n]: f"w{e}{d}" for n, (e, d) in arrays.items()})
        exact = {n: f"w{e}{d}" for n, (e, d) in arrays.items()}
        prover = self._prove_with(trial, checked, exact, opaque)
        if not self.small and self._may_overflow(prover):
            self.small = True
            return self._attempt(arrays, wanted, opaque)
        useless = {n for n in cname if cname[n] not in prover.facts.kinds}
        if useless:
            return useless
        nodes = {n._pid: n for n, _ in prover.nodes if hasattr(n, "_pid")}
        views = {n for n, k in prover.env.items() if k in _VIEWS and n not in checked}
        bad = {n for n in views if not self._simply_bound(prover, n)}
        if bad:
            return bad
        in_c: Dict[int, bool] = {}
        written: Set[str] = set()
        number: Set[str] = set()
        reads: Set[str] = set()
        for name in (*cname, *views):
            uses = list(prover._loads(cname.get(name, name)))
            for u in uses:
                if name in wanted:
                    in_c[u._pid] = name in rebound or prover.in_c(u)
                    continue
                ok = self._candidate(prover, u) and prover.array_use_ok(u)
                in_c[u._pid] = ok
                p = prover.parent[id(u)] if ok else None
                if isinstance(p, ast.Subscript):
                    reads.add(name)
                    if isinstance(p.ctx, ast.Store):
                        written.add(name)
            if name in wanted and name not in rebound:
                if not any(in_c[u._pid] for u in uses):
                    useless.add(name)
                if wanted[name] == "float" and all(
                    self._same_for_int(prover, u) for u in uses
                ):
                    number.add(name)
        useless |= {n for n in arrays if n not in reads}
        if useless:
            return useless
        # ``p[i]`` was read as a row, so ``i`` must not be a slice.
        for pid in rows:
            sub = nodes.get(pid)
            if sub is None or not in_c.get(sub.value._pid):
                return {n for n in cols}

        # ... then with the object wherever an object is needed.
        body = copy_tree(template)
        cview = {n: unique(n + self.suffix) for n in sorted(views & reads)}
        plain = _FunctionProver(self.owner, FunctionFacts(body, self.facts.qual))
        rename = {**cname, **cview}
        self._rename_where(plain, rename, lambda n: (
            n.id in rebound or in_c.get(n._pid, False)
        ))
        self._bind_views(body, cview)
        checked = {cname[n]: k for n, k in wanted.items()}
        for n, (e, d) in arrays.items():
            checked[cname[n]] = f"{'w' if n in written else 'c'}{e}{d}"
        exact.update({
            n: "int" if k == "index" else "float" for n, k in wanted.items()
            if n not in rebound and n not in number
        })
        exact.update({n: prover.env[n] for n in views})
        prover = self._prove_with(body, checked, exact, opaque)
        facts = prover.facts
        ints = {n: cname[n] for n, k in wanted.items() if k == "index"}
        ints.update({c: c for c in ints.values()})
        conditions = prove(prover, ints, {n: cname[n] for n in arrays})
        lost = {n for n in cname if cname[n] not in facts.kinds}
        lost |= {n for n in cview if cview[n] not in facts.kinds}
        if lost:
            return lost

        fast = FastBody(body, facts)
        fast.falls_through = prover.falls_through
        fast.checks = {n: (cname[n], "") for n in cname}
        for n, k in wanted.items():
            fast.checks[n] = cname[n], (
                f"type({{0}}) is int and {-SMALL} <= {{0}} <= {SMALL}"
                if k == "index" and self.small else
                "int" if k == "index" else "number" if n in number else "float")
            if n in self.constants:
                # Like any variable of a module it may be missing.
                fast.checks[n] = cname[n], f"{n!r} in globals() and " + CHECKS.get(
                    fast.checks[n][1], fast.checks[n][1])
        for n, (e, d) in arrays.items():
            name = _ELEMENTS[e][2]
            fast.checks[n] = cname[n], (
                f"_ptp_is_array({{0}}, {name[0]!r}, {d}, {cols.get(n, -1)}, {n in written}"
                + (")" if name.endswith("64") else ", 4)")
                + (" and _ptp_is_small({0})" if self.small else ""))
        if any(k in ("npf4", "npi4") or k[1:2] in ("s", "j") and k in _VIEWS
               for k in facts.kinds.values()):
            # The first check has made sure that numpy is there.
            last = next(reversed(arrays))
            fast.checks[last] = cname[last], fast.checks[last][1] + " and _ptp_is_weak()"
            fast.narrow = True
        fast.renamed = {c: n for n, c in rename.items()}

        # Both bodies share one set of variables, so a name with another type
        # in this body needs a variable of its own.
        own = {}
        for name, kind in facts.kinds.items():
            if name not in fast.renamed and self.facts.kinds.get(name) != kind:
                own[name] = unique(name + self.suffix)
        for name in self.facts.kinds:
            if name not in facts.kinds:
                if name in self.facts.typed_args:
                    return None
                own[name] = unique(name + "__o")
        if own.keys() & self.facts.typed_args.keys():
            return None
        _Rename(own).visit(ast.Module(body.body, []))
        facts.kinds = {own.get(n, n): k for n, k in facts.kinds.items()}
        facts.intervals = {own.get(n, n): v for n, v in facts.intervals.items()}
        facts.shadow |= set(own.values())
        fast.renamed.update({c: n for n, c in own.items() if c in facts.kinds})
        for table in ("env", "exact", "bindings", "bounds"):
            setattr(prover, table, {
                own.get(n, n): v for n, v in getattr(prover, table).items()})

        tags = {
            n: unique(n + "__t") for n, k in facts.kinds.items() if k in _TAGGED
        }
        lower = _Lower(prover, tags)
        lower.run(body)
        if lower.gain < 10 or lower.gain <= 2 * lower.loss:
            return None
        fast.tags = sorted(lower.live)
        if conditions is not None:
            make_twin(fast, conditions, unique)
        return fast

    @staticmethod
    def _may_overflow(prover: _ArrayProver) -> bool:
        """Is there a product like ``i * width`` that needs small factors?"""
        return any(
            isinstance(n, ast.BinOp) and isinstance(n.op, ast.Mult)
            and prover.kind(n.left) == prover.kind(n.right) == "int"
            and prover.bounds_of(n) is None
            and prover.bounds_of(n.left) and prover.bounds_of(n.right)
            for n, _ in prover.nodes
        )

    @staticmethod
    def _rename_where(prover, names: Dict[str, str], where) -> None:
        for n, _ in prover.nodes:
            if isinstance(n, ast.Name) and n.id in names and where(n):
                n.id = names[n.id]

    def _prove_with(self, node, checked, exact, opaque) -> _ArrayProver:
        facts = FunctionFacts(node, self.facts.qual)
        facts.shadow = set(self.facts.shadow)
        facts.is_nested = self.facts.is_nested
        facts.checked = True
        node.args.kwonlyargs = [*node.args.kwonlyargs, *(ast.arg(c) for c in checked)]
        node.args.kw_defaults = [*node.args.kw_defaults, *(None for _ in checked)]
        node._ptp_facts = facts
        prover = _ArrayProver(self.owner, facts, checked, exact, opaque)
        if self.small:
            prover.limit = SMALL
            facts.lengths = {c: SMALL for c, k in checked.items() if k in _VIEWS}
        prover.prove()
        facts.typed_args = {}
        return prover

    @staticmethod
    def _simply_bound(prover: _ArrayProver, name: str) -> bool:
        """Only bound by ``name = np.zeros(...)`` statements."""
        plain = sum(
            isinstance(n, ast.Assign) and len(n.targets) == 1
            and isinstance(n.targets[0], ast.Name) and n.targets[0].id == name
            and isinstance(n.value, ast.Call)
            for n, _ in prover.nodes
        )
        return plain == len(prover.bindings[name])

    @staticmethod
    def _bind_views(body: ast.AST, cview: Dict[str, str]) -> None:
        """Add ``view = array`` after every statement that binds *array*."""
        for n in ast.walk(ast.Module(body.body, [])):
            for field in ("body", "orelse", "finalbody"):
                stmts = getattr(n, field, None)
                if not isinstance(stmts, list):
                    continue
                out = []
                for s in stmts:
                    out.append(s)
                    if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name):
                        name = s.targets[0].id
                        if name in cview:
                            out.append(ast.Assign(
                                [ast.Name(cview[name], ast.Store())],
                                ast.Name(name, ast.Load()),
                            ))
                stmts[:] = out

    @staticmethod
    def _same_for_int(prover, use: ast.Name) -> bool:
        p = prover.parent.get(id(use))
        if isinstance(p, ast.BinOp) and isinstance(p.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            other = p.right if p.left is use else p.left
            if prover.kind(other) in ("npf", "npf4") and not any(
                isinstance(n, ast.Name) and n.id == use.id for n in ast.walk(other)
            ):
                return True
        if isinstance(p, ast.AugAssign) and prover.kind(p.target) not in (
            "float", "npf", "npf4", "real", "real4"
        ):
            return False  # an int stays an int there
        return _Specializer._same_for_int(prover, use)


class _Lower:
    """Rewrites a proven body for Cython: numbers of numpy are calculated in C
    and become numpy objects where they leave it.

    *want* says what is done with an expression: ``c`` needs a C double,
    ``raw`` takes any C number or object (Cython converts it), ``test`` looks
    at its truth only and ``obj`` needs the very object Python would have.
    """

    def __init__(self, prover: _ArrayProver, tags: Dict[str, str]) -> None:
        self.p = prover
        self.tags = tags
        self.live: Set[str] = set()
        self.weight = 1
        #: calculations done in C and numbers turned into objects.
        self.gain = self.loss = 0
        self._tag_stmts: List[Tuple[ast.Assign, List[Tuple[str, ast.expr]]]] = []

    def run(self, func: ast.AST) -> None:
        func.body = self.block(func.body)
        self._drop_dead_tags(func)

    # -- tags ---------------------------------------------------------------------
    def tag(self, node: ast.expr) -> ast.expr:
        """C expression: 1 for a numpy number, 0 for a float, 2 for an int."""
        k = self.p.kind(node)
        if k in ("npf", "npf4"):
            return ast.Constant(1)
        if k == "float":
            return ast.Constant(0)
        if k == "int":
            return ast.Constant(2)
        if isinstance(node, ast.Name):
            return ast.Name(self.tags[node.id], ast.Load())
        if isinstance(node, ast.UnaryOp):
            return self.tag(node.operand)
        if isinstance(node, ast.Call):
            return self.tag(node.args[0])
        parts = [
            self.tag(x) if self.p.kind(x) in _TAGGED else ast.Constant(0)
            for x in (node.left, node.right)
        ]
        return self._call("_ptp_tag", *parts)

    def _set_tags(self, pairs) -> List[ast.stmt]:
        """The statement that updates the tags after an assignment."""
        items = [
            (self.tags[t.id], tag) for t, tag in pairs
            if isinstance(t, ast.Name) and t.id in self.tags
        ]
        if not items:
            return []
        stmt = ast.Assign([], ast.Constant(None))
        self._tag_stmts.append((stmt, items))
        return [stmt]

    def _drop_dead_tags(self, func: ast.AST) -> None:
        mine = {id(s) for s, _ in self._tag_stmts}
        every = set(self.tags.values())

        def names(root) -> Set[str]:
            return {
                n.id for n in ast.walk(root) if isinstance(n, ast.Name) and n.id in every
            }

        live: Set[str] = names(ast.Module(func.body, []))
        while True:
            more = set(live)
            for _, items in self._tag_stmts:
                for name, value in items:
                    if name in more:
                        more |= names(value)
            if more == live:
                break
            live = more
        self.live = live
        for stmt, items in self._tag_stmts:
            items = [(n, v) for n, v in items if n in live]
            targets = [ast.Name(n, ast.Store()) for n, _ in items]
            values = [v for _, v in items]
            if len(items) == 1:
                stmt.targets, stmt.value = targets, values[0]
            elif items:
                stmt.targets = [ast.Tuple(targets, ast.Store())]
                stmt.value = ast.Tuple(values, ast.Load())

        class Clean(ast.NodeTransformer):
            def visit_Assign(self, node):
                return None if id(node) in mine and not node.targets else node

        for s in func.body:
            Clean().visit(s)
        func.body = [s for s in func.body if not (id(s) in mine and not s.targets)]

    # -- expressions -----------------------------------------------------------------
    @staticmethod
    def _call(name: str, *args: ast.expr) -> ast.Call:
        return ast.Call(ast.Name(name, ast.Load()), list(args), [])

    def expr(self, node: ast.expr, want: str) -> ast.expr:
        k = self.p.kind(node)
        if k in _NP:
            if want == "obj":
                self.loss += self.weight
                tag = self.tag(node) if k in _TAGGED else None
                value = self.value(node, k)
                name = {"npi": "_ptp_int64", "npf": "_ptp_float64",
                        "npi4": "_ptp_int32", "npf4": "_ptp_float32"}.get(k)
                if name is not None:
                    return self._call(name, value)
                return self._call(
                    "_ptp_number4" if k in _FLOAT32 else "_ptp_number", value, tag)
            value = self.value(node, k)
            if want == "c4":
                return value if k == "npf4" else self._call("__ptp_float__", value)
            wide = k not in _INTS and k != "npf4"
            return value if want != "c" or wide else self._call("__ptp_double__", value)
        if want == "c4":
            return self._call("__ptp_float__", self.expr(node, "c"))
        if want != "c":
            return self.other(node, want)
        in_c = isinstance(node, ast.Name) and self.p._is_c(node)
        number = node.operand if isinstance(node, ast.UnaryOp) else node
        small = isinstance(number, ast.Constant) and (
            type(number.value) is float or abs(number.value) <= MAX_EXACT)
        node = self.other(node, "obj")
        return node if in_c or small else self._call("__ptp_double__", node)

    def value(self, node: ast.expr, k: str) -> ast.expr:
        """A numpy number as a C expression."""
        if isinstance(node, ast.Name):
            return node
        if isinstance(node, ast.Subscript):
            if self.p.is_view(node.value):
                self.gain += self.weight
                return self._element(node)
            node.slice = self.expr(node.slice, "obj")
            return self._call({
                "npi": "__ptp_int64__", "npi4": "__ptp_int32__", "npf4": "__ptp_float__",
            }.get(k, "__ptp_double__"), node)
        self.gain += self.weight
        want = "c4" if k == "npf4" else "c"
        if isinstance(node, ast.UnaryOp):
            node.operand = self.expr(node.operand, want)
            return node
        if isinstance(node, ast.IfExp):
            node.test = self.expr(node.test, "test")
            node.body, node.orelse = self.expr(node.body, want), self.expr(node.orelse, want)
            return node
        if isinstance(node, ast.Call):
            node.args = [self.expr(a, want) for a in node.args]
            if node.func.id == "abs":
                node.func.id = "_ptp_abs4" if k == "npf4" else "_ptp_abs"
            return node
        return self.arithmetic(node.left, node.op, node.right, k)

    def arithmetic(self, left, op, right, k: str) -> ast.expr:
        if k in _INTS:
            name = {ast.Add: "_ptp_iadd", ast.Sub: "_ptp_isub", ast.Mult: "_ptp_imul"}[type(op)]
            if k == "npi4":
                return self._call(name + "4", self._int32(left), self._int32(right))
            return self._call(name, self.expr(left, "raw"), self.expr(right, "raw"))
        if isinstance(op, ast.Pow):
            if k == "npf4":
                return self._call(PREFIX + NUMPY_POWER4, self.expr(left, "c4"), right)
            return self._call(PREFIX + NUMPY_POWER, self.expr(left, "c"), right)
        if k == "npf4":
            a, b = self.expr(left, "c4"), self.expr(right, "c4")
            if isinstance(op, (ast.Div, ast.Mod)):
                return self._call("_ptp_div4" if isinstance(op, ast.Div) else "_ptp_mod4", a, b)
            return ast.BinOp(a, op, b)
        if k == "real4":
            tag = self.tag(ast.BinOp(left, op, right))
            name = {ast.Add: "add", ast.Sub: "sub", ast.Mult: "mul", ast.Div: "div",
                    ast.Mod: "mod"}[type(op)]
            return self._call(
                f"_ptp_r{name}4", self.expr(left, "c"), self.expr(right, "c"), tag)
        safe = k == "npf" or _nonzero(right)
        tag = None
        if isinstance(op, ast.Div) and not safe:
            tag = self.tag(ast.BinOp(left, op, right))
        a, b = self.expr(left, "c"), self.expr(right, "c")
        if isinstance(op, ast.Mod):
            return self._call("_ptp_mod", a, b)
        if isinstance(op, ast.Div):
            return self._call("_ptp_div", a, b) if safe else self._call("_ptp_fdiv", a, b, tag)
        return ast.BinOp(a, op, b)

    def _int32(self, node: ast.expr, store: bool = False) -> ast.expr:
        """An operand for an int32, or a value for an element (*store*)."""
        k = self.p.kind(node)
        if k == "npi4":
            return self.expr(node, "raw")
        name = "_ptp_store4" if store else "_ptp_weak4"
        if k == "npi":
            return self._call(name + "_int64", self.expr(node, "raw"))
        bounds = self.p.bounds_of(node)
        value = const_int(node)
        in_c = self.p._is_c(node) if value is None else abs(value) < 2**62
        node = self.expr(node, "raw")
        if in_c and bounds is not None and -SMALL <= bounds[0] and bounds[1] <= SMALL:
            return self._call("__ptp_int32__", node)
        return self._call(name if in_c else name + "_object", node)

    def _assigned(self, target: ast.expr, value: ast.expr) -> ast.expr:
        """*value* for ``target = value``."""
        if not self.p._c_target(target):
            return self.expr(value, "obj")
        elem = ""
        if isinstance(target, ast.Subscript):
            elem = _VIEWS[self.p.kind(target.value)][0]
        if elem == "j":
            return self._int32(value, store=True)
        # An int becomes a double first, then it is rounded again.
        twice = elem == "s" and self.p.kind(value) in ("int", "index")
        return self.expr(value, "c" if twice else "raw")

    def _compared(self, parts: List[ast.expr]) -> List[ast.expr]:
        """Operands of a comparison: a Python number next to a float32 is
        rounded to one."""
        kinds = [self.p.kind(x) for x in parts]
        python = {"float", "int", "index", "real4", "num4"}
        tags = [self.tag(x) if k in ("real4", "num4") else None for x, k in zip(parts, kinds)]
        out = []
        for i, x in enumerate(parts):
            near = [j for j in (i - 1, i + 1) if 0 <= j < len(parts)]
            if kinds[i] not in python:
                out.append(self.expr(x, "c"))
            elif any(kinds[j] == "npf4" for j in near):
                out.append(self.expr(x, "c4"))
            else:
                tag = next((tags[j] for j in near if tags[j] is not None), None)
                x = self.expr(x, "c")
                out.append(self._call("_ptp_as4", x, tag) if tag is not None else x)
        return out

    def _element(self, node: ast.Subscript) -> ast.Subscript:
        """``view[i, j]``: any integer will do as an index."""
        if isinstance(node.slice, ast.Tuple):
            node.slice.elts = [self.expr(e, "raw") for e in node.slice.elts]
        else:
            node.slice = self.expr(node.slice, "raw")
        return node

    def other(self, node: ast.expr, want: str) -> ast.expr:
        """An expression that is not a numpy number itself."""
        inner = want if want == "test" else "obj"
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            return node  # mentions no C variable
        if isinstance(node, ast.Compare):
            parts = [node.left, *node.comparators]
            mode = "obj"
            if want == "test" and self.p.compares_in_c(node):
                kinds = {self.p.kind(x) for x in parts}
                mode = "raw" if kinds <= {*_INTS, "int", "index"} else "c"
                self.gain += self.weight
                if kinds & _FLOAT32:
                    parts = self._compared(parts)
                    node.left, node.comparators = parts[0], parts[1:]
                    return node
            parts = [self.expr(x, mode) for x in parts]
            node.left, node.comparators = parts[0], parts[1:]
            return node
        if isinstance(node, ast.BoolOp):
            node.values = [self.expr(v, inner) for v in node.values]
            return node
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            node.operand = self.expr(node.operand, "test")
            return node
        if isinstance(node, ast.IfExp):
            node.test = self.expr(node.test, "test")
            node.body, node.orelse = self.expr(node.body, inner), self.expr(node.orelse, inner)
            return node
        if isinstance(node, ast.Call):
            mode = "raw" if self._takes_c(node) else "obj"
            if self.p._c_function(node) and self.p._is_c(node):
                self.gain += self.weight
            node.func = self.expr(node.func, "obj")
            node.args = [self.expr(a, mode) for a in node.args]
            for kw in node.keywords:
                kw.value = self.expr(kw.value, "obj")
            return node
        for field, value in ast.iter_fields(node):
            if isinstance(value, ast.expr):
                setattr(node, field, self.expr(value, "obj"))
            elif isinstance(value, list):
                value[:] = [
                    self.expr(v, "obj") if isinstance(v, ast.expr) else v for v in value
                ]
        return node

    def _takes_c(self, node: ast.Call) -> bool:
        """Calls that give the same result for a plain float or int."""
        f, owner = node.func, self.p.owner
        if isinstance(f, ast.Name):
            if f.id in ("float", "int", "range") and self.p._builtin(f.id):
                return len(node.args) == 1 or f.id == "range"
            return f.id not in self.p.facts.shadow and owner.math_direct.get(f.id) in _MATH_FLOAT
        return (
            isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
            and f.value.id in owner.math_names and f.value.id not in self.p.facts.shadow
            and f.attr in _MATH_FLOAT and f.attr not in ("dist", "fsum")
        )

    # -- statements ----------------------------------------------------------------------
    def block(self, stmts: List[ast.stmt]) -> List[ast.stmt]:
        out: List[ast.stmt] = []
        for s in stmts:
            out += self.stmt(s)
        return out

    def _target(self, t: ast.expr) -> ast.expr:
        if isinstance(t, ast.Subscript) and self.p.is_view(t.value):
            self.gain += self.weight
            return self._element(t)
        if isinstance(t, (ast.Tuple, ast.List)):
            t.elts = [self._target(e) for e in t.elts]
            return t
        return t if isinstance(t, ast.Name) else self.other(t, "obj")

    def stmt(self, s: ast.stmt) -> List[ast.stmt]:
        if isinstance(s, ast.Assign):
            if (
                isinstance(s.targets[0], ast.Name) and isinstance(s.value, ast.Name)
                and self.p.is_view(s.targets[0])
            ):
                return [s]  # view = array
            pairs = _pairs(s)
            if pairs is None:
                tags = [(t, self.tag(s.value)) for t in s.targets
                        if isinstance(t, ast.Name) and t.id in self.tags]
                if len(s.targets) == 1:
                    s.value = self._assigned(s.targets[0], s.value)
                else:
                    in_c = all(self.p._c_target(t) for t in s.targets)
                    s.value = self.expr(s.value, "raw" if in_c else "obj")
            else:
                tags = [(t, self.tag(v)) for t, v in pairs
                        if isinstance(t, ast.Name) and t.id in self.tags]
                s.value.elts = [self._assigned(t, v) for t, v in pairs]
            s.targets = [self._target(t) for t in s.targets]
            return [s, *self._set_tags(tags)]
        if isinstance(s, ast.AnnAssign):
            if s.value is None:
                return [s]
            tags = []
            if isinstance(s.target, ast.Name) and s.target.id in self.tags:
                tags = [(s.target, self.tag(s.value))]
            s.value = self._assigned(s.target, s.value)
            s.target = self._target(s.target)
            return [s, *self._set_tags(tags)]
        if isinstance(s, ast.AugAssign):
            return self._aug_assign(s)
        if isinstance(s, (ast.If, ast.While, ast.Assert)):
            deeper = isinstance(s, ast.While)
            self.weight *= 10 if deeper else 1
            s.test = self.expr(s.test, "test")
            if isinstance(s, ast.Assert):
                s.msg = s.msg and self.expr(s.msg, "obj")
                return [s]
            s.body = self.block(s.body)
            self.weight //= 10 if deeper else 1
            s.orelse = self.block(s.orelse)
            return [s]
        if isinstance(s, (ast.For, ast.AsyncFor)):
            s.iter = self.expr(s.iter, "obj")
            self.weight *= 10
            s.target = self._target(s.target)
            s.body = self.block(s.body)
            self.weight //= 10
            s.orelse = self.block(s.orelse)
            return [s]
        self._generic(s)
        return [s]

    def _generic(self, node: ast.AST) -> None:
        for field, value in ast.iter_fields(node):
            if isinstance(value, ast.expr):
                setattr(node, field, self.expr(value, "obj"))
            elif isinstance(value, list) and value:
                if isinstance(value[0], ast.stmt):
                    setattr(node, field, self.block(value))
                    continue
                for i, v in enumerate(value):
                    if isinstance(v, ast.expr):
                        value[i] = self.expr(v, "obj")
                    elif isinstance(v, ast.AST) and not isinstance(v, getattr(ast, "pattern", ())):
                        self._generic(v)  # handlers, with items, cases

    def _aug_assign(self, s: ast.AugAssign) -> List[ast.stmt]:
        t = s.target
        load = copy.copy(t)
        load.ctx = ast.Load()
        if not self.p._c_target(t) or self.p.kind(load) not in _NP:
            s.value = self.expr(s.value, "obj")
            if not isinstance(t, ast.Name):
                s.target = self._target(t)
            return [s]
        k = self.p.kind(ast.BinOp(load, s.op, s.value))
        tags = []
        if isinstance(t, ast.Name) and t.id in self.tags:
            tags = [(t, self.tag(ast.BinOp(load, s.op, s.value)))]
        self.gain += self.weight
        # C looks at ``a[i]`` last, which shows if both sides raise.
        ordered = isinstance(t, ast.Name) or not self.p._repeatable(t) or not any(
            isinstance(n, (ast.Subscript, ast.Div, ast.FloorDiv, ast.Mod))
            for n in ast.walk(s.value)
        )
        # ``s += x`` is calculated in the type of C, which has to be the same.
        single = k == "npf4" and self.p.kind(load) != "npf4" or k == "real4"
        plain = isinstance(s.op, (ast.Add, ast.Sub, ast.Mult)) and k not in _INTS
        if plain and ordered and not single:
            s.value = self.expr(s.value, "c4" if k == "npf4" else "c")
            s.target = self._target(t)
            return [s, *self._set_tags(tags)]
        value = self.arithmetic(copy_tree(load), s.op, s.value, k)
        if k == "npi" and self.p.kind(load) == "npi4":
            value = self._call("_ptp_store4_int64", value)
        return [ast.Assign([self._target(t)], value), *self._set_tags(tags)]
