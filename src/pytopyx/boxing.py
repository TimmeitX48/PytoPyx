"""Keep C arithmetic out of the places where it differs from Python's.

Cython evaluates an operator in C as soon as both operands have a C type --
including literals and builtins such as ``len()`` or ``hash()``.  Most of the
time the result is the same.  These cases differ, and :class:`Boxer` turns one
operand into a Python object (``<object>(x)``) so that Python does the work:

* integer arithmetic that could leave 64 bits (``hash(x) * 31``, ``i * i``);
* ``//`` and ``%`` on doubles (``1.0 // 0.1`` is 9 in Python, 10 in C) and ``**``;
* expressions that pick one of several values of different types: Cython
  converts them to a common C type, so ``max(0, x)`` would return ``0.0``;
* a character, which is a number in C: only comparisons and a few methods
  use the number.

A literal and the result of ``ord()`` are a C ``long``, which has 32 bits on
Windows.  An operation that needs more gets a 64-bit operand.
"""

from __future__ import annotations

import ast
import re
from typing import Dict, List, Optional, Set, Tuple

from .arrays import HELPERS as ARRAY_HELPERS
from .libm import FLOAT_POWER, MAX_EXPONENT, PREFIX
from .libm import HELPERS as MATH_HELPERS
from .prover import (
    CHAR_METHODS,
    _BIT_OPS,
    _CTYPE,
    _ITEMS,
    INT64,
    MAX_EXACT,
    MAX_LEN,
    SMALL,
    FunctionFacts,
    ProvenTypes,
    call_bounds,
    char_compare,
    combine,
    const_int,
    hull,
    is_char_literal,
)
from .sequences import GET_ITEM

#: Marker calls, printed as ``<object>(...)`` and ``<Py_ssize_t>(...)`` by the generator.
OBJECT_MARK = "__ptp_object__"
WIDE_MARK = "__ptp_wide__"

#: C-level kind of what the helpers return.
HELPERS = {
    **ARRAY_HELPERS, WIDE_MARK: "int",
    **{f: "double" if _ITEMS[k] == "float" else "int" for k, f in GET_ITEM.items()},
}

#: Makes a string of a character where a cast would bind too weakly.
CHAR_HELPER = "_ptp_char"
CHAR_SUPPORT = f"cdef inline object {CHAR_HELPER}(object c):\n    return c\n"

#: builtins Cython may turn into C code with a C result.
_C_BUILTINS = frozenset(
    "len ord hash abs float int bool isinstance issubclass callable hasattr "
    "min max pow divmod round sum any all".split()
)
_PICKERS = frozenset({"min", "max"})
_BOX_ARGS = frozenset({"pow", "divmod"})

#: ``%5s`` in a format string.
_PADDED = re.compile(r"%[^%a-zA-Z]*\d[^%a-zA-Z]*[sra]")

#: ``ord`` with the exception of Python.  Cython's own raises a ValueError for
#: a string of another length.
ORD_HELPER = "_ptp_ord"
ORD_SUPPORT = f'''\
cdef inline long {ORD_HELPER}(object c) except -1:
    if isinstance(c, str) and len(<str>c) != 1:
        raise TypeError(
            f"ord() expected a character, but string of length {{len(<str>c)}} found")
    return ord(c)
'''

_NO_FACTS = FunctionFacts(None, "<module>")


def boxed(node: ast.expr) -> ast.expr:
    return _marked(node, OBJECT_MARK)


def _marked(node: ast.expr, mark: str) -> ast.expr:
    return ast.copy_location(ast.Call(ast.Name(mark, ast.Load()), [node], []), node)


class Boxer(ast.NodeTransformer):
    """Rewrites a module whose functions carry their proven types."""

    def __init__(self, types: ProvenTypes) -> None:
        self.types = types
        self.facts = _NO_FACTS
        #: ``math`` functions and powers that are calculated in C.
        self.math: Set[str] = set()
        #: ``CHAR_HELPER`` is used.
        self.chars = False
        #: calls of ``ord`` with an object, see ``ORD_HELPER``.
        self.ords: List[ast.Call] = []
        #: items of bytes or of a list of floats are read.
        self.items = False

    # -- characters ---------------------------------------------------------
    def _is_text(self, node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and self.facts.kinds.get(node.id) == "str"

    def _is_char(self, node: ast.AST) -> bool:
        """A character that is a C number unless it gets boxed."""
        if isinstance(node, ast.Name):
            return self.facts.kinds.get(node.id) == "char"
        return (
            isinstance(node, ast.Subscript) and self._is_text(node.value)
            and self.ckind(node.slice) in ("int", "bint")
        )

    def _raw(self, node: ast.expr) -> ast.expr:
        """*node*, left a C number if it is a character."""
        if self._is_char(node):
            return node if isinstance(node, ast.Name) else self.generic_visit(node)
        return self.visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load) and self._is_char(node):
            return boxed(node)
        return node

    def visit_Subscript(self, node):
        load = isinstance(node.ctx, ast.Load)
        char = load and self._is_char(node)
        items = self._items_of(node)
        node.value = self._owner(node.value)
        node.slice = self.visit(node.slice)
        if items is not None:
            self.items = True
            return ast.copy_location(ast.Call(
                ast.Name(GET_ITEM[items], ast.Load()), [node.value, node.slice], []), node)
        return boxed(node) if char else node

    def _items_of(self, node: ast.Subscript) -> Optional[str]:
        kind = self.facts.kinds.get(getattr(node.value, "id", ""))
        return kind if kind in _ITEMS else None

    def visit_Attribute(self, node):
        node.value = self._owner(node.value)
        return node

    def _owner(self, node: ast.expr) -> ast.expr:
        """*node* in front of ``.name`` or ``[i]``."""
        if not self._is_char(node):
            return self.visit(node)
        self.chars = True
        return ast.copy_location(
            ast.Call(ast.Name(CHAR_HELPER, ast.Load()), [self._raw(node)], []), node)

    def visit_NamedExpr(self, node):
        node.value = self.visit(node.value)
        return boxed(node) if self._is_char(node.target) else node

    def visit_Assign(self, node):
        chars = all(isinstance(t, ast.Name) and self._is_char(t) for t in node.targets)
        node.value = self._raw(node.value) if chars else self.visit(node.value)
        node.targets = [self.visit(t) for t in node.targets]
        return node

    # -- scopes -------------------------------------------------------------
    def _function(self, node):
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        self._defaults(node.args)
        saved, self.facts = self.facts, node._ptp_facts
        node.body = self._stmts(node.body)
        for fast in node._ptp_facts.all_bodies:
            self.facts = fast.facts
            fast.node.body = self._stmts(fast.node.body)
        self.facts = saved
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = _function

    def _defaults(self, args: ast.arguments) -> None:
        args.defaults = [self.visit(d) for d in args.defaults]
        args.kw_defaults = [d and self.visit(d) for d in args.kw_defaults]

    def _stmts(self, stmts):
        return [self.visit(s) for s in stmts]

    def _untyped_scope(self, node):
        """Names of an inner scope never refer to C variables."""
        saved, self.facts = self.facts, _NO_FACTS
        node = self.generic_visit(node)
        self.facts = saved
        return node

    visit_ListComp = visit_SetComp = visit_DictComp = _untyped_scope
    visit_GeneratorExp = _untyped_scope

    def visit_Lambda(self, node):
        self._defaults(node.args)
        saved, self.facts = self.facts, _NO_FACTS
        node.body = self.visit(node.body)
        self.facts = saved
        return node

    def visit_ClassDef(self, node):
        node.bases = [self.visit(b) for b in node.bases]
        saved, self.facts = self.facts, _NO_FACTS
        node.body = self._stmts(node.body)
        self.facts = saved
        return node

    def visit_AnnAssign(self, node):  # annotations are left verbatim
        node.target = self.visit(node.target)
        if node.value is not None:
            node.value = self.visit(node.value)
        return node

    # -- truth tests: mixed operand types are harmless there -------------------
    def _test(self, node: ast.expr) -> ast.expr:
        if isinstance(node, ast.BoolOp):
            node.values = [self._test(v) for v in node.values]
            return node
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            node.operand = self._test(node.operand)
            return node
        return self.visit(node)

    def _visit_tested(self, node):
        node.test = self._test(node.test)
        for field, value in ast.iter_fields(node):
            if field == "test":
                continue
            if isinstance(value, list):
                setattr(node, field, [self.visit(v) for v in value])
            elif isinstance(value, ast.AST):
                setattr(node, field, self.visit(value))
        return node

    visit_If = visit_While = visit_Assert = _visit_tested

    # -- value-picking expressions --------------------------------------------
    def _uniform(self, items: List[ast.expr]) -> List[ast.expr]:
        kinds = [self.ckind(x) for x in items]
        if len(set(kinds)) == 1 and kinds[0] in ("double", "int", "bint", "obj"):
            return items
        return [x if k == "obj" else boxed(x) for x, k in zip(items, kinds)]

    def visit_BoolOp(self, node):
        node.values = self._uniform([self.visit(v) for v in node.values])
        return node

    def visit_IfExp(self, node):
        node.test = self._test(node.test)
        node.body, node.orelse = self._uniform(
            [self.visit(node.body), self.visit(node.orelse)]
        )
        return node

    def visit_Call(self, node):
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in CHAR_METHODS and not (
            node.args or node.keywords
        ) and self._is_char(f.value):
            f.value = self._raw(f.value)
            return node
        if (
            isinstance(f, ast.Name) and f.id == "ord" and len(node.args) == 1
            and self.types.is_builtin("ord") and "ord" not in self.facts.shadow
            and self._is_char(node.args[0])
        ):
            node.args = [self._raw(node.args[0])]
            return node
        if isinstance(f, ast.Name) and f.id == "ord" and len(node.args) == 1 and not (
            node.keywords or is_char_literal(node.args[0])
            or isinstance(node.args[0], ast.Starred)
        ):
            self.ords.append(node)
        node = self.generic_visit(node)
        name = self.types.math_function(node, self.facts.shadow)
        if name and self.facts is not _NO_FACTS and all(map(self._is_double, node.args)):
            return self._c_call(name, node.args, node)
        if isinstance(node.func, ast.Name) and node.func.id in MATH_HELPERS:
            self.math.add(node.func.id[len(PREFIX):])
        if isinstance(node.func, ast.Name) and len(node.args) >= 2:
            if not any(isinstance(a, ast.Starred) for a in node.args):
                if node.func.id in _PICKERS:
                    node.args = self._uniform(node.args)
                elif node.func.id in _BOX_ARGS:
                    node.args = [
                        a if self.ckind(a) == "obj" else boxed(a) for a in node.args
                    ]
        return node

    def _c_call(self, name: str, args: List[ast.expr], node: ast.AST) -> ast.Call:
        self.math.add(name)
        return ast.copy_location(
            ast.Call(ast.Name(PREFIX + name, ast.Load()), args, []), node)

    def _is_double(self, node: ast.expr) -> bool:
        """A C number that converts to double like in Python."""
        k = self.ckind(node)
        if k != "int":
            return k == "double"
        r = self._interval(node)
        return r is not None and max(map(abs, r)) <= MAX_EXACT

    def _power(self, left: ast.expr, right: ast.expr, node: ast.AST) -> Optional[ast.Call]:
        """``x ** 2`` of a C double, with the result of Python."""
        n = const_int(right)
        if self.ckind(left) == "double" and n is not None and 0 <= n <= MAX_EXPONENT:
            return self._c_call(FLOAT_POWER, [left, ast.Constant(n)], node)
        return None

    def visit_Compare(self, node):
        if char_compare(node, self._is_char, self._is_text):
            node.left = self._raw(node.left)
            node.comparators = [self._raw(x) for x in node.comparators]
            return node
        node = self.generic_visit(node)
        parts = [node.left, *node.comparators]
        if any(self.ckind(x) == "double" for x in parts):
            # C would round such an int to a double before comparing.
            parts = [
                boxed(x) if self._inexact(x) else x for x in parts
            ]
            node.left, node.comparators = parts[0], parts[1:]
        if all(self.ckind(x) in ("double", "int") for x in parts):
            node.left = self._c_literal(node.left)
            node.comparators = [self._c_literal(x) for x in node.comparators]
        return node

    def _c_literal(self, node: ast.expr) -> ast.expr:
        """A literal of more than 32 bits is an object to Cython."""
        n = const_int(node)
        return _marked(node, WIDE_MARK) if n is not None and (
            SMALL < abs(n) <= MAX_EXACT) else node

    def _is_wide(self, node: ast.expr) -> bool:
        """Has the C integer *node* 64 bits for certain?"""
        if isinstance(node, ast.Name):
            return self.facts.kinds.get(node.id) in ("index", "long")
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", "")
            return name in (WIDE_MARK, "len") or (
                name in ("min", "max") and all(map(self._is_wide, node.args)))
        if isinstance(node, ast.BinOp):
            shift = isinstance(node.op, (ast.LShift, ast.RShift))
            return self._is_wide(node.left) or not shift and self._is_wide(node.right)
        if isinstance(node, ast.UnaryOp):
            return self._is_wide(node.operand)
        if isinstance(node, ast.IfExp):
            return self._is_wide(node.body) and self._is_wide(node.orelse)
        return self._is_shape(node)

    def _widen(self, node: ast.BinOp) -> None:
        """Make C calculate *node* with enough bits."""
        if not {self.ckind(node.left), self.ckind(node.right)} <= {"double", "int", "bint"}:
            return
        node.left, node.right = self._c_literal(node.left), self._c_literal(node.right)
        if self.ckind(node) != "int":
            return
        left, right = self._interval(node.left), self._interval(node.right)
        shift = isinstance(node.op, (ast.LShift, ast.RShift))
        largest = max(map(abs, combine(left, node.op, right)))
        if (largest > SMALL or shift and right[1] > 31) and not (
            self._is_wide(node.left) or not shift and self._is_wide(node.right)
        ):
            node.left = _marked(node.left, WIDE_MARK)

    def _inexact(self, node: ast.expr) -> bool:
        """An int that may be no double (lengths are, for lack of memory)."""
        if const_int(node) is not None:
            return abs(const_int(node)) > MAX_EXACT
        if self.ckind(node) != "int" or not any(
            isinstance(n, ast.Name) and self.facts.kinds.get(n.id) == "long"
            for n in ast.walk(node)
        ):
            return False
        r = self._interval(node)
        return r is None or max(map(abs, r)) > MAX_EXACT

    # -- arithmetic --------------------------------------------------------------
    def visit_BinOp(self, node):
        node = self.generic_visit(node)
        if (
            isinstance(node.op, ast.Mod) and isinstance(node.right, ast.Tuple)
            and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str)
            and _PADDED.search(node.left.value)
        ):
            # Cython makes an f-string of it, which pads on the other side.
            node.right = boxed(node.right)
            return node
        if not self._c_safe(node.left, node.op, node.right):
            if isinstance(node.op, ast.Pow):
                power = self._power(node.left, node.right, node)
                if power is not None:
                    return power
            # A boxed literal is still a constant to Cython, so box the
            # operand that is not one.
            # For ``**`` Cython looks through a cast on the left side.
            if (
                isinstance(node.op, ast.Pow)
                or isinstance(node.left, ast.Constant)
                or const_int(node.left) is not None
            ):
                node.right = boxed(node.right)
            else:
                node.left = boxed(node.left)
        else:
            self._widen(node)
        return node

    def visit_UnaryOp(self, node):
        if isinstance(node.op, ast.Not):
            return self._test(node)
        node = self.generic_visit(node)
        if (
            const_int(node) is None
            and self.ckind(node.operand) in ("int", "bint", "?")
            and self._interval(node.operand) is None
        ):
            node.operand = boxed(node.operand)
        return node

    def visit_AugAssign(self, node):
        node = self.generic_visit(node)
        t = node.target
        typed = (
            isinstance(t, ast.Name) and self.facts.kinds.get(t.id) in ("float", "long")
            or self._is_float_attr(t)
        )
        if typed:
            load = ast.parse(ast.unparse(t), mode="eval").body
            if not self._c_safe(load, node.op, node.value):
                if isinstance(node.op, ast.Pow):
                    value = self._power(load, node.value, node) or ast.BinOp(
                        load, node.op, boxed(node.value))
                else:
                    value = ast.BinOp(boxed(load), node.op, node.value)
                return ast.copy_location(ast.Assign([t], value), node)
            if self.ckind(node.value) == "int":
                node.value = self._c_literal(node.value)
        elif isinstance(t, ast.Subscript) and self.ckind(t) == "double":
            if isinstance(node.op, (ast.Pow, ast.FloorDiv, ast.Mod)):
                node.value = boxed(node.value)
        return node

    def _c_safe(self, left: ast.expr, op: ast.operator, right: ast.expr) -> bool:
        """May this operation be evaluated in C?"""
        a, b = self.ckind(left), self.ckind(right)
        if "obj" in (a, b):
            return True  # a Python operation already
        if isinstance(op, ast.Pow):
            # C pow() may differ from Python's in the last digit; acceptable
            # only for the explicit numeric mode and a plain exponent.
            e = const_int(right)
            return (
                self.types.trust and not self.facts.checked
                and a == "double" and e is not None and e >= 0
            )
        if isinstance(op, (ast.Add, ast.Sub, ast.Mult, ast.Div)) and "double" in (a, b):
            return True
        if "double" in (a, b):
            return False
        if isinstance(op, _BIT_OPS) and a == b == "bint":
            return False  # ``True & True`` is a bool
        if self._interval(left) is None or self._interval(right) is None:
            return False
        if isinstance(op, ast.Div):
            return all(
                max(map(abs, self._interval(x))) < 2**53 for x in (left, right)
            )
        return combine(self._interval(left), op, self._interval(right)) is not None

    def _interval(self, node: ast.expr) -> Optional[Tuple[int, int]]:
        """Bounds of a C integer expression, None when not provable."""
        v = const_int(node)
        if v is not None:
            return (v, v) if abs(v) <= INT64 // 2 else None
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return 0, 1
        if isinstance(node, ast.Name):
            return self.facts.intervals.get(node.id)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == WIDE_MARK:
                return self._interval(node.args[0])
            if node.func.id == GET_ITEM["bytes"]:
                return 0, 255
            if (
                self.types.is_builtin(node.func.id)
                and node.func.id not in self.facts.shadow
                and node.args and not node.keywords
                and not any(isinstance(a, ast.Starred) for a in node.args)
            ):
                if node.func.id in ("isinstance", "bool"):
                    return 0, 1
                return call_bounds(node, self._interval, self._length)
            return None
        if self._is_shape(node):
            return 0, self._length(node.value.value)
        if isinstance(node, ast.IfExp) and self.ckind(node) == "int":
            return hull([self._interval(node.body), self._interval(node.orelse)])
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                return 0, 1
            r = self._interval(node.operand)
            if r is None or isinstance(node.op, ast.UAdd):
                return r
            return (-r[1], -r[0]) if isinstance(node.op, ast.USub) else (~r[1], ~r[0])
        if isinstance(node, ast.BinOp) and self.ckind(node) == "int":
            a, b = self._interval(node.left), self._interval(node.right)
            return combine(a, node.op, b) if a and b else None
        return None

    def _length(self, node: ast.expr) -> int:
        name = node.id if isinstance(node, ast.Name) else ""
        return self.facts.lengths.get(name, MAX_LEN)

    def _is_shape(self, node: ast.expr) -> bool:
        """``a.shape[0]`` of a typed array."""
        return (
            isinstance(node, ast.Subscript) and const_int(node.slice) is not None
            and isinstance(node.value, ast.Attribute) and node.value.attr == "shape"
            and isinstance(node.value.value, ast.Name)
            and "[" in _CTYPE[self.facts.kinds.get(node.value.value.id, "list")]
        )

    # -- what Cython sees -----------------------------------------------------------
    def _is_float_attr(self, node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == self.facts.self_name
            and node.attr in self.facts.self_attrs
        )

    def ckind(self, node: ast.expr) -> str:
        """C-level kind: ``double``, ``int``, ``bint``, ``obj`` or ``?``."""
        kinds: Dict[str, str] = self.facts.kinds
        if isinstance(node, ast.Constant):
            return {bool: "bint", int: "int", float: "double"}.get(
                type(node.value), "obj"
            )
        if isinstance(node, ast.Name):
            return {
                "float": "double", "npf": "double", "real": "double", "num": "double",
                "npf4": "double", "real4": "double", "num4": "double",
                "index": "int", "long": "int", "npi": "int", "npi4": "int",
            }.get(kinds.get(node.id, ""), "obj")
        if isinstance(node, ast.Attribute):
            if self._is_float_attr(node):
                return "double"
            return "?" if node.attr == "shape" else "obj"
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name):
                if f.id == OBJECT_MARK:
                    return "obj"
                if f.id in HELPERS:
                    return HELPERS[f.id]
                if f.id in MATH_HELPERS:
                    return "double"
                if f.id in ("len", "ord") and self._interval(node) is not None:
                    return "int"
                if f.id in ("min", "max", "abs") and self._interval(node) is not None:
                    if all(self.ckind(a) == "int" for a in node.args):
                        return "int"
                if (
                    f.id in ("min", "max", "abs") and node.args and not node.keywords
                    and self.types.is_builtin(f.id) and f.id not in self.facts.shadow
                    and all(self.ckind(a) == "double" for a in node.args)
                ):
                    return "double"
                if f.id in self.types.c_functions or f.id in _C_BUILTINS:
                    return "?"
                return "obj"
            if self.types.c_functions and ast.unparse(f) in self.types.c_functions:
                return "?"
            if isinstance(f, ast.Attribute):
                v = f.value
                if isinstance(v, (ast.Constant, ast.JoinedStr)) or (
                    isinstance(v, ast.Name) and v.id in kinds
                ):
                    return "?"  # str/list/dict methods are partly C functions
            return "obj"
        if isinstance(node, ast.BinOp):
            a, b = self.ckind(node.left), self.ckind(node.right)
            if "obj" in (a, b):
                return "obj"
            if isinstance(node.op, ast.Pow):
                safe = a == "double" and self._c_safe(node.left, node.op, node.right)
                return "double" if safe else "?"
            if "?" in (a, b):
                return "?"
            if "double" in (a, b) or isinstance(node.op, ast.Div):
                return "double"
            return "int"
        if isinstance(node, ast.UnaryOp):
            if isinstance(node.op, ast.Not):
                return "bint"
            k = self.ckind(node.operand)
            return "int" if k == "bint" else k
        if isinstance(node, ast.Subscript):
            v = node.value
            if self._is_shape(node):
                return "int"
            if isinstance(v, ast.Name) and v.id in kinds:
                if kinds[v.id] in _ITEMS:
                    return HELPERS[GET_ITEM[kinds[v.id]]]
                ctype = _CTYPE[kinds[v.id]]
                if "[" in ctype:
                    return "double" if "double" in ctype or "float" in ctype else "int"
                return "?"
            if isinstance(v, (ast.Constant, ast.JoinedStr)):
                return "?"
            return "?" if self.ckind(v) == "?" else "obj"
        if isinstance(node, ast.IfExp):
            if self.ckind(node.body) == self.ckind(node.orelse) == "int":
                return "int"
        # A tuple of numbers is a C struct to Cython.
        if isinstance(
            node, (ast.Compare, ast.BoolOp, ast.IfExp, ast.NamedExpr, ast.Tuple)
        ):
            return "?"
        return "obj"
