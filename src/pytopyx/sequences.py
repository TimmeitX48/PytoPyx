"""Functions that go through bytes or through lists of floats.

An item of ``bytes`` is an int below 256, so checksums and parsers can calculate
with it in C.  The body for that runs if the argument is a plain ``bytes``.

A list may hold anything.  The body for lists of floats looks at the type of
every item it reads; at the first one that is no float it gives up and the
ordinary body starts from the beginning.  Nobody can tell, because such a body
only exists for functions that change nothing but their own variables.
"""

from __future__ import annotations

import ast
import builtins
from typing import Dict, List, Optional, Set

from .prover import (
    _MATH_CONST,
    FastBody,
    FunctionFacts,
    _all_names,
    _args_of,
    _FunctionProver,
    _Specializer,
    const_int,
    copy_tree,
)

#: kind of an argument -> function that reads one of its items.
GET_ITEM = {"bytes": "_ptp_byte", "floats": "_ptp_float_at"}
#: Returns the exception that an item of another type raises.
OTHER_ITEM = "_ptp_other_item"

SUPPORT = '''\
cdef extern from *:
    """
    static CYTHON_INLINE int _ptp_byte(PyObject *x, Py_ssize_t i) {
        Py_ssize_t n = PyBytes_GET_SIZE(x);
        if (i < 0) i += n;
        if (i < 0 || i >= n) {
            PyErr_SetString(PyExc_IndexError, "index out of range");
            return -1;
        }
        return ((unsigned char *)PyBytes_AS_STRING(x))[i];
    }
    static PyObject *_ptp_other_item(void) {
        static PyObject *other = NULL;
        if (!other) other = PyErr_NewException("pytopyx.OtherItem", NULL, NULL);
        Py_XINCREF(other);
        return other;
    }
    static double _ptp_no_float(void) {
        PyObject *other = _ptp_other_item();
        if (other) {
            PyErr_SetNone(other);
            Py_DECREF(other);
        }
        return -1;
    }
    static CYTHON_INLINE double _ptp_float_at(PyObject *x, Py_ssize_t i) {
        Py_ssize_t n = PyList_GET_SIZE(x);
        PyObject *item;
        if (i < 0) i += n;
        if (i < 0 || i >= n) {
            PyErr_SetString(PyExc_IndexError, "list index out of range");
            return -1;
        }
        item = PyList_GET_ITEM(x, i);
        return PyFloat_CheckExact(item) ? PyFloat_AS_DOUBLE(item) : _ptp_no_float();
    }
    """
    int _ptp_byte(object, Py_ssize_t) except -1
    object _ptp_other_item()
    double _ptp_float_at(object, Py_ssize_t) except? -1
'''

_SHRINKING = (
    ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift, ast.Mod, ast.FloorDiv, ast.Mult)
#: builtins that run no code of the program when they get numbers.
_HARMLESS = frozenset("len range min max abs float int bool round zip enumerate".split())


class _ItemSpecializer(_Specializer):
    """Builds the body for arguments of the kind :attr:`KIND`."""

    KIND = ""

    def _possible(self) -> bool:
        return (
            super()._possible() and all(map(self.base._builtin, ("bytes", "list", "len")))
            and any(isinstance(n, (ast.For, ast.While)) for n, _ in self.base.nodes)
        )

    def build(self) -> Optional[FastBody]:
        if self.facts.typed_args or not self._possible():
            return None
        self.base._collect()
        #: the arguments in question.
        self.sources = {
            a.arg for a in _args_of(self.node) if self._goes_through(a.arg)}
        if not self.sources:
            return None
        self._analyse(
            _IndexLoops(self.sources, _all_names(self.node)).visit(copy_tree(self.node)))
        self._prepare()
        fast = super().build()
        if fast is None or not any(k == self.KIND for _, k in fast.checks.values()):
            return None
        return fast

    def _prepare(self) -> None:
        """Change the function before it is analysed."""

    def _analyse(self, node: ast.AST) -> None:
        """Go on with the function *node*."""
        ast.fix_missing_locations(node)
        facts = FunctionFacts(node, self.facts.qual)
        facts.shadow = set(self.facts.shadow)
        self.node = node
        self.base = _FunctionProver(self.owner, facts)

    def _guess(self, param: ast.arg) -> Optional[str]:
        return self.KIND if param.arg in self.sources else super()._guess(param)

    def _goes_through(self, name: str) -> bool:
        """Are the items of the argument *name* read one by one?"""
        base = self.base
        if name in base.bindings:
            return False
        for n in base._loads(name):
            p = base.parent.get(id(n))
            if isinstance(p, ast.Subscript) and p.value is n:
                above = base.parent.get(id(p))
                return not (
                    isinstance(p.slice, (ast.Slice, ast.Tuple))
                    or isinstance(p.slice, ast.Constant) and type(p.slice.value) is not int
                    or isinstance(above, (ast.Subscript, ast.Attribute)) and above.value is p
                )
            if isinstance(p, ast.Call) and getattr(p.func, "id", "") in ("enumerate", "zip"):
                n, p = p, base.parent.get(id(p))
            if isinstance(p, ast.For) and p.iter is n:
                return True
        return False


class BytesSpecializer(_ItemSpecializer):
    KIND = "bytes"
    SUFFIX = "__b"

    def _possible(self) -> bool:
        return super()._possible() and any(
            isinstance(n, (ast.BinOp, ast.AugAssign)) and isinstance(n.op, _SHRINKING)
            for n, _ in self.base.nodes
        )


class FloatsSpecializer(_ItemSpecializer):
    KIND = "floats"
    SUFFIX = "__f"

    def _possible(self) -> bool:
        return super()._possible() and self._can_restart()

    def build(self) -> Optional[FastBody]:
        fast = super().build()
        if fast is None:
            return None
        # An argument of another type, or a list used as a whole, may run any code.
        params = {a.arg for a in _args_of(self.facts.node)}
        left = {n.id for s in fast.node.body for n in ast.walk(s) if isinstance(n, ast.Name)}
        if left & (params - fast.checks.keys() | self.sources):
            return None
        fast.restarts = True
        return fast

    def _can_restart(self) -> bool:
        """Does the function change nothing but its own variables?"""
        owner, base = self.owner, self.base
        base._collect()
        params = {a.arg for a in _args_of(self.node)}
        local = params | set(base.bindings)

        def is_new_list(node: Optional[ast.AST]) -> bool:
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
                return is_new_list(node.left) or is_new_list(node.right)
            return isinstance(node, ast.List)

        def is_own(node: ast.AST) -> bool:
            """A list that only this function knows."""
            return (
                isinstance(node, ast.Name) and node.id in base.bindings
                and node.id not in params and all(map(is_new_list, base.bindings[node.id]))
            )

        def is_error(node: ast.AST) -> bool:
            kind = getattr(builtins, getattr(node, "id", ""), None)
            return (
                isinstance(kind, type) and issubclass(kind, Exception)
                and base._builtin(node.id))

        def harmless(node: ast.AST) -> bool:
            if isinstance(node, ast.Name):
                return (
                    node.id in local or node.id in owner.constants or is_error(node)
                    or owner.math_direct.get(node.id) in _MATH_CONST)
            if isinstance(node, ast.Attribute):
                return (
                    getattr(node.value, "id", None) in owner.math_names
                    and node.value.id not in local and node.attr in _MATH_CONST)
            if isinstance(node, ast.Call):
                f = node.func
                known = (
                    isinstance(f, ast.Name) and f.id in _HARMLESS and base._builtin(f.id)
                    or owner.math_function(node, base.facts.shadow) is not None or is_error(f)
                    or isinstance(f, ast.Attribute) and f.attr == "append" and is_own(f.value))
                return known and not node.keywords and all(map(harmless, node.args))
            if isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
                return is_own(node.value) and harmless(node.slice)
            if isinstance(node, ast.AnnAssign):
                return harmless(node.target) and (node.value is None or harmless(node.value))
            return isinstance(node, _PLAIN) and all(
                harmless(n) for n in ast.iter_child_nodes(node)
                if not isinstance(
                    n, (ast.expr_context, ast.operator, ast.unaryop, ast.boolop, ast.cmpop)))

        return all(map(harmless, self.node.body))

    def _prepare(self) -> None:
        """Let ``s = 0`` start a sum of floats as ``0.0``.

        Another variable tells whether something has been added; if not, every
        use that could tell 0 from 0.0 gets the int."""
        self._analyse(_OneByOne().visit(copy_tree(self.node)))
        self.base._collect()
        wanted: Dict[str, str] = {}
        args = self.node.args
        for p in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            guess = self._guess(p)
            if guess is not None:
                wanted[p.arg] = guess
        used = _all_names(self.node)
        seen: Set[str] = set()
        # A sum may be calculated from another one.
        while self._start_sums(wanted, used, seen):
            pass

    def _start_sums(self, wanted: Dict[str, str], used: Set[str], seen: Set[str]) -> bool:
        """Change the sums that are not *seen* yet.  Was there any?"""
        prover = self._trial(wanted, {n: n + self.SUFFIX for n in wanted})
        changed = False
        for name, values in prover.bindings.items():
            starts = {const_int(v) for v in values} - {None}
            if name in seen or len(starts) != 1 or any(
                const_int(v) is None and not (
                    isinstance(v, ast.BinOp) and id(v) not in prover.parent  # ``s += v``
                    and isinstance(v.op, (ast.Add, ast.Sub, ast.Mult))
                    and prover.kind(v.right) == "float")
                for v in values
            ) or len(values) < 2:
                continue
            seen.add(name)
            flag = name + "__n"
            while flag in used:
                flag += "n"
            used.add(flag)
            sums = _FloatSum(name, flag, starts.pop())
            node = sums.visit(copy_tree(self.node))
            if sums.possible:
                self._analyse(node if sums.told_apart else _Without(flag).visit(node))
                changed = True
        return changed

    def _pays_off(self, fast: FastBody, prover: _FunctionProver) -> bool:
        """Is a float calculated or compared in a loop?"""
        def in_c(n: ast.AST) -> bool:
            if isinstance(n, ast.AugAssign):
                return isinstance(n.target, ast.Name) and prover.env.get(n.target.id) == "float"
            if isinstance(n, ast.BinOp):
                return prover.kind(n) == "float" and prover._is_c(n)
            if not isinstance(n, ast.Compare):
                return False
            parts = [n.left, *n.comparators]
            return "float" in map(prover.kind, parts) and all(map(prover._is_c, parts))

        return any(prover._weight(n) >= 5 and in_c(n) for n, _ in prover.nodes)


_PLAIN = (
    ast.Assign, ast.AugAssign, ast.For, ast.While, ast.If, ast.Return, ast.Raise, ast.Pass,
    ast.Break, ast.Continue, ast.Expr, ast.Constant, ast.BinOp, ast.UnaryOp, ast.BoolOp,
    ast.Compare, ast.IfExp, ast.Subscript, ast.Tuple, ast.List,
)


def _name(name: str, ctx: Optional[ast.expr_context] = None) -> ast.Name:
    return ast.Name(name, ctx or ast.Load())


def _call(name: str, *args: ast.expr) -> ast.Call:
    return ast.Call(_name(name), list(args), [])


def _assign(target: ast.expr, value: ast.expr) -> ast.stmt:
    return ast.Assign([target], value)


class _IndexLoops(ast.NodeTransformer):
    """Write loops over *lists* as loops over their indexes."""

    def __init__(self, lists: Set[str], used: Set[str]) -> None:
        self.lists = lists
        self.used = used

    def visit_For(self, node: ast.For) -> ast.AST:
        self.generic_visit(node)
        source, targets = node.iter, [node.target]
        counter: List[ast.expr] = []
        kind = getattr(source.func, "id", "") if isinstance(source, ast.Call) else ""
        if kind in ("zip", "enumerate"):
            if not isinstance(node.target, ast.Tuple):
                return node
            targets = list(node.target.elts)
            sources = source.args
            if kind == "enumerate":
                counter, targets = targets[:1], targets[1:]
        else:
            sources = [source]
        if len(targets) != len(sources) or not sources or not all(
            isinstance(s, ast.Name) and s.id in self.lists for s in sources
        ) or not all(isinstance(t, ast.Name) for t in (*counter, *targets)):
            return node
        index = "__ptp_i__"
        while index in self.used:
            index += "_"
        self.used.add(index)
        lengths = [_call("len", copy_tree(s)) for s in sources]
        node.iter = _call("range", lengths[0] if len(lengths) == 1 else _call("min", *lengths))
        node.target = _name(index, ast.Store())
        node.body = [
            *(_assign(c, _name(index)) for c in counter),
            *(_assign(t, ast.Subscript(s, _name(index), ast.Load()))
              for t, s in zip(targets, sources)),
            *node.body,
        ]
        return node


class _OneByOne(ast.NodeTransformer):
    """Write ``a = b = 0`` as two assignments."""

    def visit_Assign(self, node: ast.Assign):
        if const_int(node.value) is None or not all(
                isinstance(t, ast.Name) for t in node.targets):
            return node
        return [_assign(t, copy_tree(node.value)) for t in node.targets]


class _FloatSum(ast.NodeTransformer):
    """Make the variable *name* a float, see ``FloatsSpecializer._prepare``."""

    def __init__(self, name: str, flag: str, start: int) -> None:
        self.name, self.flag, self.start = name, flag, start
        self.possible = True
        #: the flag is needed.
        self.told_apart = False

    def visit_Assign(self, node: ast.Assign):
        self.generic_visit(node)
        if not any(isinstance(t, ast.Name) and t.id == self.name for t in node.targets):
            return node
        if len(node.targets) > 1:
            self.possible = False
            return node
        node.value = ast.Constant(float(self.start))
        return [node, _assign(_name(self.flag, ast.Store()), ast.Constant(0))]

    def visit_AnnAssign(self, node: ast.AnnAssign):
        if isinstance(node.target, ast.Name) and node.target.id == self.name:
            self.possible = False
        return self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign):
        self.generic_visit(node)
        if not isinstance(node.target, ast.Name) or node.target.id != self.name:
            return node
        return [node, _assign(_name(self.flag, ast.Store()), ast.Constant(1))]

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        # ``s / n`` is the same for 0 and 0.0.
        if isinstance(node.op, ast.Div) and self.start == 0 and (
            isinstance(node.left, ast.Name) and node.left.id == self.name
        ):
            node.right = self.visit(node.right)
            return node
        return self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        parts = [node.left, *node.comparators]
        if all(isinstance(op, (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE))
               for op in node.ops):
            parts = [p if isinstance(p, ast.Name) and p.id == self.name else self.visit(p)
                     for p in parts]
            node.left, node.comparators = parts[0], parts[1:]
            return node
        return self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> ast.expr:
        if node.id != self.name or not isinstance(node.ctx, ast.Load):
            return node
        self.told_apart = True
        return ast.IfExp(_name(self.flag), node, ast.Constant(self.start))


class _Without(ast.NodeTransformer):
    """Remove the assignments to *name*."""

    def __init__(self, name: str) -> None:
        self.name = name

    def visit_Assign(self, node: ast.Assign) -> Optional[ast.stmt]:
        return None if getattr(node.targets[0], "id", None) == self.name else node
