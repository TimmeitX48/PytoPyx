"""Loops that run on several cores (``--parallel``).

The body without index checks (:mod:`pytopyx.dense`) calculates in C, so its
loops can run without the GIL.  A loop ``for i in range(n)`` is shared among
threads if that cannot change the result:

* what is assigned to a variable stays inside one iteration, or the variable
  is an int that is only counted up (``hits += 1``).  Sums of floats depend on
  the order of the additions, so such loops stay as they are;
* an array that is written is only used at one position of an axis that belongs
  to the iteration: ``p[i, 0]``, ``c[i, j]``;
* on entry the arrays are found to be apart in memory, and there is enough
  work to pay for starting the threads.

The threads cannot raise.  Where Python would (``math.sqrt(-1.0)``), a counter
is changed instead.  Then the arrays get their old contents back and the
ordinary loop runs, which raises the right exception at the right moment.
"""

from __future__ import annotations

import ast
import copy
import re
from typing import Dict, Iterable, List, Set, Tuple

from .dense import CYTHON
from .libm import HELPERS as MATH_HELPERS
from .libm import PREFIX
from .prover import _CTYPE, const_int

PRANGE = "_ptp_prange"
#: prefix of the variables declared here.
_VAR = "_ptp_par_"
#: Work, in simple operations, that pays for waking the threads up (about 0.5 ms).
ENOUGH = 2_000_000
#: a loop with a constant, smaller number of iterations is not shared.
_FEW = 8

#: helpers that calculate in C -> kind of the result.
_PURE = {
    **dict.fromkeys(
        "_ptp_div _ptp_mod _ptp_abs _ptp_div4 _ptp_mod4 _ptp_abs4 _ptp_as4 _ptp_radd4"
        " _ptp_rsub4 _ptp_rmul4 _ptp_rmod4 __ptp_double__ __ptp_float__".split(), "f"),
    **dict.fromkeys(
        "_ptp_iadd _ptp_isub _ptp_imul _ptp_iadd4 _ptp_isub4 _ptp_imul4 _ptp_tag"
        " __ptp_int64__ __ptp_int32__".split(), "i"),
}
#: helpers that may raise -> what the threads call, kind of the result.
_FALLIBLE = {
    "_ptp_fdiv": ("_ptp_par_fdiv", "f"),
    "_ptp_rdiv4": ("_ptp_par_rdiv4", "f"),
    "_ptp_weak4": ("_ptp_par_int4", "i"),
    "_ptp_store4": ("_ptp_par_int4", "i"),
    "_ptp_store4_int64": ("_ptp_par_int4", "i"),
}
#: ``math`` functions that never raise.
_TOTAL = {"fabs", "copysign", "radians", "degrees"}

#: The C part, also the mark by which the build finds modules that need OpenMP.
MARK = "_ptp_openmp"
SUPPORT = '''
from cython.parallel cimport prange as _ptp_prange
from cpython.buffer cimport PyBUF_SIMPLE as _ptp_simple
from cpython.buffer cimport Py_buffer as _ptp_buffer
from cpython.buffer cimport PyBuffer_Release as _ptp_release
from cpython.buffer cimport PyObject_GetBuffer as _ptp_get_buffer
cdef extern from * nogil:
    """
    #include <math.h>
    #include <stdlib.h>
    #ifdef _OPENMP
    #include <omp.h>
    #endif
    #ifndef _WIN32
    #include <unistd.h>
    static long _ptp_openmp_pid = 0;
    #endif
    /* One core stays free: a loop is as fast as its slowest thread, and that is
       one that has to share its core with another program. */
    static int _ptp_openmp_threads(void) {
    #ifdef _OPENMP
        int n = omp_get_max_threads();
        return n > 2 && !getenv("OMP_NUM_THREADS") ? n - 1 : n;
    #else
        return 1;
    #endif
    }
    /* The runtime of gcc hangs in a process forked from one with threads, so
       only the process that loaded the module starts any. */
    static void _ptp_openmp_start(void) {
    #ifndef _WIN32
        _ptp_openmp_pid = (long)getpid();
    #endif
    }
    static int _ptp_openmp(double work) {
        if (!(work >= %d)) return 0;
    #ifdef _OPENMP
        if (omp_in_parallel() || omp_get_max_threads() < 2) return 0;
    #ifndef _WIN32
        if (_ptp_openmp_pid != (long)getpid()) return 0;
    #endif
        return 1;
    #else
        return 0;
    #endif
    }
    static volatile long _ptp_failures = 0;
    static double _ptp_fail(void) {
        #ifdef _OPENMP
        #pragma omp atomic
        #endif
        _ptp_failures++;
        return (double)NAN;
    }
    static CYTHON_INLINE double _ptp_trips(double start, double stop, double step) {
        double n = ceil((stop - start) / step);
        return n > 0 ? n : 0;
    }
    """
    void _ptp_openmp_start() noexcept
    int _ptp_openmp(double) noexcept
    int _ptp_openmp_threads() noexcept
    long _ptp_failures
    double _ptp_fail() noexcept
    double _ptp_trips(double, double, double) noexcept

_ptp_openmp_start()

cdef bint _ptp_apart(object a, object b) except -1:
    """Do the contiguous arrays *a* and *b* share no memory?"""
    cdef _ptp_buffer x, y
    _ptp_get_buffer(a, &x, _ptp_simple)
    try:
        _ptp_get_buffer(b, &y, _ptp_simple)
    except:
        _ptp_release(&x)
        raise
    apart = <char*>x.buf + x.len <= <char*>y.buf or <char*>y.buf + y.len <= <char*>x.buf
    _ptp_release(&x)
    _ptp_release(&y)
    return apart
''' % ENOUGH

_HELPERS = {
    "_ptp_par_div": '''
cdef inline double _ptp_par_div(double a, double b) noexcept nogil:
    return _ptp_div(a, b) if b != 0 else _ptp_fail()
''',
    # The divisor is known to be there: it is tested before the loop.
    "_ptp_par_floordiv": '''
cdef inline long long _ptp_par_floordiv(long long a, long long b) noexcept nogil:
    cdef long long q
    if b == -1 or b == 0:
        return -a
    with _ptp_cython.cdivision(True):
        q = a // b
        if a % b != 0 and (a < 0) != (b < 0):
            q -= 1
    return q
''',
    "_ptp_par_mod": '''
cdef inline long long _ptp_par_mod(long long a, long long b) noexcept nogil:
    cdef long long r
    if b == -1 or b == 0:
        return 0
    with _ptp_cython.cdivision(True):
        r = a % b
    return r + b if r != 0 and (r < 0) != (b < 0) else r
''',
    "_ptp_par_iabs": '''
cdef inline long long _ptp_par_iabs(long long a) noexcept nogil:
    return -a if a < 0 else a
''',
    "_ptp_par_fdiv": '''
cdef inline double _ptp_par_fdiv(double a, double b, int tag) noexcept nogil:
    return _ptp_div(a, b) if b != 0 or tag == 1 else _ptp_fail()
''',
    "_ptp_par_rdiv4": '''
cdef inline double _ptp_par_rdiv4(double a, double b, int tag) noexcept nogil:
    return _ptp_cdiv4(a, b, tag) if b != 0 or tag == 1 else _ptp_fail()
''',
    "_ptp_par_int4": '''
cdef inline int _ptp_par_int4(long long x) noexcept nogil:
    if not -2147483648 <= x <= 2147483647:
        _ptp_fail()
        return 0
    return <int>x
''',
}


def nogil(support: str) -> str:
    """The helpers of the module, callable without the GIL."""
    return support.replace("cdef extern from *:", "cdef extern from * nogil:")


def support(used: Iterable[str], math: str) -> str:
    """Cython code for the helpers *used*; *math* is that of :mod:`libm`."""
    out = [SUPPORT]
    serial = {name: text for text, name in re.findall(
        r"^(cdef inline \w+ (_ptp_\w+)\(.*\n(?:    .*\n)+)", math, re.M)}
    for name in sorted(used):
        if name in _HELPERS:
            out.append(_HELPERS[name])
            continue
        # A function of libm: what it leaves to Python is a failure here.
        text = serial[PREFIX + name[len(_VAR):]].replace(PREFIX, _VAR, 1)
        text = re.sub(r"\) (?:except\? -1|noexcept):", ") noexcept nogil:", text, count=1)
        text = re.sub(r"return .*(?:_ptp_math|_ptp_np_|<object>).*", "return _ptp_fail()", text)
        out.append("\n" + text)
    return "".join(out)


class _No(Exception):
    """The loop cannot be shared."""


# ----------------------------------------------------------------------
# Which variables are read later
# ----------------------------------------------------------------------

def _names(node: ast.AST, ctx=(ast.Load,)) -> Set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ctx)}


class _Liveness:
    """Variables whose value may still be read, going backwards."""

    def __init__(self) -> None:
        #: id of a loop -> what may be read after it.
        self.after: Dict[int, Set[str]] = {}

    def block(self, stmts, live, brk=frozenset(), cont=frozenset()) -> Set[str]:
        live = set(live)
        for s in reversed(stmts):
            live = self.stmt(s, live, brk, cont)
        return live

    def stmt(self, s, live, brk, cont) -> Set[str]:
        if isinstance(s, ast.Return):
            return _names(s)
        if isinstance(s, ast.Break):
            return set(brk)
        if isinstance(s, ast.Continue):
            return set(cont)
        if isinstance(s, ast.If):
            return _names(s.test) | self.block(s.body, live, brk, cont) | self.block(
                s.orelse, live, brk, cont)
        if isinstance(s, ast.With) and _directives(s):
            return self.block(s.body, live, brk, cont)
        if isinstance(s, (ast.For, ast.While)):
            head = s.iter if isinstance(s, ast.For) else s.test
            after = self.block(s.orelse, live, brk, cont)
            before = set(after)
            while True:
                inside = self.block(s.body, before | _names(head), live, before | _names(head))
                if isinstance(s, ast.For):
                    inside -= _names(s.target, (ast.Store,))
                if inside <= before:
                    break
                before |= inside
            self.after[id(s)] = after | live
            return before | _names(head) | (
                _names(s.target) if isinstance(s, ast.For) else set())
        if isinstance(s, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            stores = _names(s, (ast.Store,))
            if isinstance(s, ast.AugAssign):
                return live | _names(s) | stores
            return live - stores | _names(s)
        if any(isinstance(n, ast.stmt) for n in ast.iter_child_nodes(s)) or not isinstance(
            s, (ast.Expr, ast.Pass, ast.Raise, ast.Delete, ast.Assert)
        ):
            # try, with, match: anything may be read, loops inside are left alone.
            return live | set(brk) | set(cont) | _names(s)
        return live | _names(s)


def _directives(s: ast.With) -> bool:
    """``with cython.boundscheck(False), ...:`` made by :mod:`dense`."""
    return any(CYTHON in _names(item.context_expr) for item in s.items)


# ----------------------------------------------------------------------
# One loop
# ----------------------------------------------------------------------

class _Loop:
    """Checks a loop and makes the version for threads; raises :class:`_No`."""

    def __init__(self, loop: ast.For, kinds: Dict[str, str], after: Set[str], builtin) -> None:
        self.kinds = kinds
        self.builtin = builtin
        self.fails = False
        self.helpers: Set[str] = set()
        #: divisors that must not be zero.
        self.nonzero: Set[str] = set()
        self.loop = loop
        body = ast.Module(loop.body, [])
        if loop.orelse or not isinstance(loop.target, ast.Name):
            raise _No
        self.i = i = loop.target.id
        self.stored = _names(body, (ast.Store, ast.Del))
        if self.ctype(i) != "i" or i in self.stored or i in after:
            raise _No
        self.counted = self._counted(body)
        private = self.stored - self.counted
        exposed = _Liveness().block(loop.body, ())
        if private & (after | exposed) or any(self.ctype(n) not in ("i", "f") for n in private):
            raise _No
        self.written = self._arrays(body)

        self.new = copy.deepcopy(loop)
        self.args = self._range(self.new)
        trips = const_int(self.args[1]) if len(self.args) == 2 else None
        if trips is not None and trips < _FEW:
            raise _No
        self.uneven = False
        self.new.body = self.block(self.new.body, top=True)
        if self.fails and any(isinstance(n, ast.While) for n in ast.walk(body)):
            raise _No  # it may never end with the result of a failure
        self.work = self._work()
        self.new.iter = ast.Call(
            ast.Name(PRANGE, ast.Load()), self.args, [
                ast.keyword("nogil", ast.Constant(True)),
                ast.keyword("num_threads", ast.Call(
                    ast.Name("_ptp_openmp_threads", ast.Load()), [], [])),
                ast.keyword("schedule", ast.Constant("guided" if self.uneven else "static")),
            ])

    # -- names and arrays ----------------------------------------------------
    def ctype(self, name: str) -> str:
        """``f``, ``i``, ``view`` or nothing for an object."""
        ctype = _CTYPE.get(self.kinds.get(name, ""), "")
        if "[" in ctype:
            return "view"
        return {"double": "f", "float": "f", "Py_ssize_t": "i", "long long": "i",
                "int": "i"}.get(ctype, "")

    def _counted(self, body: ast.AST) -> Set[str]:
        """Ints that only occur in ``n += ...`` (or only in ``n -= ...``)."""
        ops: Dict[str, Set[type]] = {}
        count: Dict[str, int] = {}
        for n in ast.walk(body):
            if isinstance(n, ast.AugAssign) and isinstance(n.target, ast.Name):
                name = n.target.id
                if self.ctype(name) == "i" and name not in _names(n.value):
                    ops.setdefault(name, set()).add(type(n.op))
                    count[name] = count.get(name, 0) + 1
        return {
            name for name, seen in ops.items()
            if seen in ({ast.Add}, {ast.Sub}) and count[name] == sum(
                isinstance(n, ast.Name) and n.id == name for n in ast.walk(body))
        }

    def _arrays(self, body: ast.AST) -> Dict[str, Set[str]]:
        """The arrays written -> all other arrays the loop looks at."""
        used: Dict[str, List[ast.Subscript]] = {}
        written: Set[str] = set()
        for n in ast.walk(body):
            if (
                isinstance(n, ast.Subscript) and isinstance(n.value, ast.Name)
                and self.ctype(n.value.id) == "view"
            ):
                used.setdefault(n.value.id, []).append(n)
                if not isinstance(n.ctx, ast.Load):
                    written.add(n.value.id)
        for name in written:
            places = [
                [ast.dump(p) if self._own(p) else "" for p in _parts(n)] for n in used[name]
            ]
            if not any(len(set(axis)) == 1 and axis[0] for axis in zip(*places)):
                raise _No
        return {name: set(used) - {name} for name in written}

    def _own(self, index: ast.expr) -> bool:
        """``i``, ``i + 1`` or ``i - 1``: a position no other iteration has."""
        if isinstance(index, ast.BinOp) and isinstance(index.op, (ast.Add, ast.Sub)):
            if const_int(index.right) is not None:
                index = index.left
        return isinstance(index, ast.Name) and index.id == self.i

    # -- statements ------------------------------------------------------------
    def block(self, stmts: List[ast.stmt], top: bool = False) -> List[ast.stmt]:
        return [new for s in stmts for new in self.stmt(s, top)]

    def stmt(self, s: ast.stmt, top: bool) -> List[ast.stmt]:
        """*top*: ``break`` would leave the shared loop."""
        if isinstance(s, (ast.Pass, ast.Continue)) or isinstance(s, ast.Break) and not top:
            return [s]
        if isinstance(s, ast.If):
            s.test = self.test(s.test)
            s.body, s.orelse = self.block(s.body, top), self.block(s.orelse, top)
            return [s]
        if isinstance(s, ast.While) and not s.orelse:
            s.test = self.test(s.test)
            s.body = self.block(s.body)
            self.uneven = True
            return [s]
        if isinstance(s, ast.For) and not s.orelse and isinstance(s.target, ast.Name):
            if self.ctype(s.target.id) != "i":
                raise _No
            s.iter = ast.Call(ast.Name("range", ast.Load()), self._range(s), [])
            s.body = self.block(s.body)
            return [s]
        if isinstance(s, ast.Assign) and len(s.targets) == 1:
            return self._assign(s, s.targets[0], s.value)
        if isinstance(s, ast.AugAssign):
            t = s.target
            if isinstance(t, ast.Name) and t.id in self.counted:
                s.value = self.expr(s.value, "i")
                return [s]
            if isinstance(t, ast.Name):
                # ``x += y`` would make a sum over all threads of it.
                load = ast.Name(t.id, ast.Load())
                value = ast.copy_location(ast.BinOp(load, s.op, s.value), s)
                return self._assign(ast.copy_location(ast.Assign([t], value), s), t, value)
            if not isinstance(s.op, (ast.Add, ast.Sub, ast.Mult)):
                raise _No
            kind = self.target(t)
            s.value = self.expr(s.value, "i" if kind == "i" else "")
            return [s]
        raise _No

    def _assign(self, s: ast.Assign, t: ast.expr, v: ast.expr) -> List[ast.stmt]:
        if isinstance(t, (ast.Tuple, ast.List)):
            if not isinstance(v, (ast.Tuple, ast.List)) or len(t.elts) != len(v.elts):
                raise _No
            v.elts = [
                self.expr(x, "i" if self.target(y) == "i" else "")
                for y, x in zip(t.elts, v.elts)
            ]
        else:
            s.value = self.expr(v, "i" if self.target(t) == "i" else "")
        return [s]

    def target(self, t: ast.expr) -> str:
        if isinstance(t, ast.Name) and self.ctype(t.id) in ("i", "f"):
            return self.ctype(t.id)
        if isinstance(t, ast.Subscript):
            return self._element(t)
        raise _No

    # -- expressions -------------------------------------------------------------
    def expr(self, node: ast.expr, want: str = "") -> ast.expr:
        """*node* for the threads; it must be a C number (of kind *want*)."""
        new, kind = self._expr(node)
        if want and kind != want:
            raise _No
        return new

    def test(self, node: ast.expr) -> ast.expr:
        if isinstance(node, ast.BoolOp):
            node.values = [self.test(v) for v in node.values]
            return node
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            node.operand = self.test(node.operand)
            return node
        if isinstance(node, ast.Compare):
            if not all(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq))
                       for op in node.ops):
                raise _No
            node.left = self.expr(node.left)
            node.comparators = [self.expr(c) for c in node.comparators]
            return node
        return self.expr(node)

    def _element(self, node: ast.Subscript) -> str:
        """An element of a typed array."""
        if not isinstance(node.value, ast.Name) or self.ctype(node.value.id) != "view":
            raise _No
        parts = [self.expr(p, "i") for p in _parts(node)]
        if isinstance(node.slice, ast.Tuple):
            node.slice.elts = parts
        else:
            node.slice = parts[0]
        ctype = _CTYPE[self.kinds[node.value.id]]
        return "f" if "double" in ctype or "float" in ctype else "i"

    def _expr(self, node: ast.expr) -> Tuple[ast.expr, str]:
        if isinstance(node, ast.Constant):
            if type(node.value) is float:
                return node, "f"
            if type(node.value) is int and abs(node.value) < 2**62:
                return node, "i"
        elif isinstance(node, ast.Name):
            if self.ctype(node.id) in ("i", "f"):
                return node, self.ctype(node.id)
        elif isinstance(node, ast.Subscript):
            v = node.value
            if isinstance(v, ast.Attribute) and v.attr == "shape":
                if (
                    isinstance(v.value, ast.Name) and self.ctype(v.value.id) == "view"
                    and const_int(node.slice) is not None
                ):
                    return node, "i"
                raise _No
            return node, self._element(node)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            node.operand, kind = self._expr(node.operand)
            return node, kind
        elif isinstance(node, ast.BinOp):
            return self._binop(node)
        elif isinstance(node, ast.IfExp):
            node.test = self.test(node.test)
            node.body, a = self._expr(node.body)
            node.orelse, b = self._expr(node.orelse)
            if a == b:
                return node, a
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if not node.keywords:
                return self._call(node, node.func.id)
        raise _No

    def _binop(self, node: ast.BinOp) -> Tuple[ast.expr, str]:
        node.left, a = self._expr(node.left)
        node.right, b = self._expr(node.right)
        value = node.right.value if isinstance(node.right, ast.Constant) else None
        if isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            return node, "f" if "f" in (a, b) else "i"
        if isinstance(node.op, ast.Pow):
            if a == "f" and b == "i" and value is not None:
                return node, "f"
        elif isinstance(node.op, ast.Div):
            if value:
                return node, "f"
            return self._helper("_ptp_par_div", [node.left, node.right]), "f"
        elif isinstance(node.op, (ast.FloorDiv, ast.Mod)) and a == b == "i":
            if value:
                return node, "i"
            # The result may be an index, so there must be no failure.
            if _names(node.right) & (self.stored | {self.i}):
                raise _No
            self.nonzero.add(ast.unparse(node.right))
            name = "_ptp_par_mod" if isinstance(node.op, ast.Mod) else "_ptp_par_floordiv"
            self.helpers.add(name)
            args = [node.left, node.right]
            return ast.Call(ast.Name(name, ast.Load()), args, []), "i"
        raise _No

    def _helper(self, name: str, args: List[ast.expr]) -> ast.Call:
        self.fails = True
        self.helpers.add(name)
        return ast.Call(ast.Name(name, ast.Load()), args, [])

    def _call(self, node: ast.Call, name: str) -> Tuple[ast.expr, str]:
        if name == "len" and self.builtin(name) and len(node.args) == 1:
            v = node.args[0]
            if isinstance(v, ast.Name) and self.ctype(v.id) == "view":
                shape = ast.Attribute(v, "shape", ast.Load())
                return ast.Subscript(shape, ast.Constant(0), ast.Load()), "i"
            raise _No
        found = [self._expr(a) for a in node.args]
        node.args = [a for a, _ in found]
        kinds = {k for _, k in found}
        if name in _PURE:
            return node, _PURE[name]
        if name in _FALLIBLE:
            new, kind = _FALLIBLE[name]
            return self._helper(new, node.args), kind
        if name in MATH_HELPERS:
            new = _VAR + name[len(PREFIX):]
            self.helpers.add(new)
            self.fails |= name[len(PREFIX):] not in _TOTAL
            return ast.Call(ast.Name(new, ast.Load()), node.args, []), "f"
        if name in ("min", "max", "abs") and self.builtin(name) and len(kinds) == 1:
            if name == "abs" and kinds == {"i"} and len(found) == 1:
                self.helpers.add("_ptp_par_iabs")  # Cython makes an object of it
                node.func = ast.Name("_ptp_par_iabs", ast.Load())
                return node, "i"
            if len(found) == 1 if name == "abs" else len(found) > 1:
                return node, kinds.pop()
        raise _No

    def _range(self, loop: ast.For) -> List[ast.expr]:
        it = loop.iter
        if not (
            isinstance(it, ast.Call) and isinstance(it.func, ast.Name)
            and it.func.id == "range" and self.builtin("range")
            and 1 <= len(it.args) <= 3 and not it.keywords
        ):
            raise _No
        args = [self.expr(a, "i") for a in it.args]
        if len(args) == 3 and not const_int(args[2]):
            raise _No
        return args if len(args) > 1 else [ast.Constant(0), *args]

    # -- work ---------------------------------------------------------------------
    def _work(self) -> str:
        """C expression for the number of operations of the whole loop."""
        changing = self.stored | {self.i}

        def trips(args: List[ast.expr]) -> str:
            texts = [ast.unparse(a) for a in args]
            return f"_ptp_trips({', '.join([*texts, '1'][:3])})"

        def cost(stmts: List[ast.stmt], guess: str) -> str:
            own = 1
            parts = []
            for s in stmts:
                if isinstance(s, (ast.For, ast.While)):
                    if any(isinstance(n, ast.Break) for n in ast.walk(s)) or isinstance(
                            s, ast.While):
                        self.uneven = True
                        count = str(_FEW)
                    elif any(_names(a) & changing or any(
                        isinstance(n, ast.Call) and n.func.id.startswith("_ptp") for n in
                        ast.walk(a)
                    ) for a in s.iter.args):
                        self.uneven = True
                        count = str(_FEW) if any(
                            _names(a) & (self.stored - {self.i}) for a in s.iter.args
                        ) else f"0.5 * {guess}"
                    else:
                        count = trips(s.iter.args)
                    parts.append(f"{count} * ({cost(s.body, guess)})")
                    continue
                if isinstance(s, ast.If):
                    own += _count(s.test)
                    parts += [cost(b, guess) for b in (s.body, s.orelse) if b]
                    continue
                own += _count(s)
            return " + ".join([str(own), *parts])

        outer = trips(self.args)
        return f"{outer} * ({cost(self.new.body, outer)})"


def _count(node: ast.AST) -> int:
    """Operations of an expression, a function of ``math`` counts as 15."""
    out = 0
    for n in ast.walk(node):
        if isinstance(n, (ast.BinOp, ast.Compare, ast.Subscript, ast.IfExp)):
            out += 1
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            slow = n.func.id.startswith(_VAR) and n.func.id not in _HELPERS
            out += 15 if slow else 0 if n.func.id.startswith("__") else 2
    return out


def _parts(node: ast.Subscript) -> List[ast.expr]:
    return node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]


# ----------------------------------------------------------------------
# A body
# ----------------------------------------------------------------------

class Parallelizer:
    """Shares the loops of one function's bodies."""

    def __init__(self, builtin, line) -> None:
        #: is the name a builtin in this function?
        self.builtin = builtin
        #: makes a statement of a line of Cython.
        self.line = line
        self.helpers: Set[str] = set()
        self.count = 0
        self.decls: List[str] = []

    def body(self, stmts: List[ast.stmt], kinds: Dict[str, str], arrays: Dict[str, str]) -> None:
        """Rewrite *stmts* in place.  *arrays*: view -> name of the array."""
        for n in ast.walk(ast.Module(stmts, [])):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
                              ast.GeneratorExp, ast.Yield, ast.YieldFrom, ast.Await)):
                return  # the variables may live in a closure
        self.kinds, self.arrays = kinds, arrays
        self.live = _Liveness()
        self.live.block(stmts, ())
        self._visit(stmts, False)

    def _visit(self, stmts: List[ast.stmt], unchecked: bool) -> None:
        out: List[ast.stmt] = []
        for s in stmts:
            if unchecked and isinstance(s, ast.For) and id(s) in self.live.after:
                try:
                    loop = _Loop(s, self.kinds, self.live.after[id(s)], self.builtin)
                    out += self._share(loop)
                    continue
                except _No:
                    pass
            inside = unchecked or isinstance(s, ast.With) and _directives(s)
            if isinstance(s, (ast.For, ast.While, ast.If, ast.With)):
                self._visit(s.body, inside)
                self._visit(getattr(s, "orelse", []), inside)
            out.append(s)
        stmts[:] = out

    def _share(self, loop: _Loop) -> List[ast.stmt]:
        pairs = {
            tuple(sorted((self.arrays[a], self.arrays[b])))
            for a, others in loop.written.items() for b in others
        }
        self.helpers |= loop.helpers
        self.count += 1
        prefix = f"{_VAR}{self.count}"
        self.decls.append(f"cdef bint {prefix}")
        test = [
            f"_ptp_openmp({loop.work})",
            *(f"({n}) != 0" for n in sorted(loop.nonzero)),
            *(f"_ptp_apart({a}, {b})" for a, b in sorted(pairs)),
        ]
        before: List[ast.stmt] = []
        after: List[ast.stmt] = []
        if loop.fails:
            self.decls.append(f"cdef long {prefix}_failures")
            restore = []
            for j, view in enumerate(sorted(loop.written)):
                array = self.arrays[view]
                self.decls.append(f"cdef object {prefix}_old{j}")
                before.append(self.line(f"{prefix}_old{j} = {array}.copy()"))
                restore.append(self.line(f"{array}[...] = {prefix}_old{j}"))
                after.append(self.line(f"{prefix}_old{j} = None"))
            for name in sorted(loop.counted):
                self.decls.append(f"cdef {_CTYPE[self.kinds[name]]} {prefix}_{name}")
                before.append(self.line(f"{prefix}_{name} = {name}"))
                restore.append(self.line(f"{name} = {prefix}_{name}"))
            before.append(self.line(f"{prefix}_failures = _ptp_failures"))
            restore.append(self.line(f"{prefix} = False"))
            failed = ast.parse(f"_ptp_failures != {prefix}_failures", mode="eval").body
            after.insert(0, ast.If(failed, restore, []))
        # The threads get the address of the views they use.  With views of their
        # own gcc still knows that nothing else changes those of the ordinary loop.
        for view in sorted(_names(loop.new) & set(self.arrays)):
            self.decls.append(f"cdef {_CTYPE[self.kinds[view]]} {prefix}_{view}")
            before.append(self.line(f"{prefix}_{view} = {view}"))
        for n in ast.walk(loop.new):
            if isinstance(n, ast.Name) and n.id in self.arrays:
                n.id = f"{prefix}_{n.id}"
        flag = ast.Name(prefix, ast.Load())
        return [
            self.line(f"{prefix} = {' and '.join(test)}"),
            ast.If(flag, [*before, loop.new, *after], []),
            ast.If(ast.UnaryOp(ast.Not(), flag), [loop.loop], []),
        ]
