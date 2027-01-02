"""AST-level optimizations that run between parsing and code generation.

Every pass must leave the observable behaviour of the module unchanged.

``fold_constants``
    Folds unary/binary/compare expressions over literals into one literal, so
    that ``i = 2 * 2.5`` is recognised as a float.  Results that would be
    printed differently from how they behave (``inf``, ``nan``, complex) and
    results that are large are left alone.

``eliminate_dead_stores``
    Drops ``x = <literal>`` when the next statement is another
    ``x = <literal>``.

``iterative_loops``
    Rewrites ``for i in range(len(a))`` / ``for i in range(a.shape[0])`` into
    ``for <fresh> in a:`` when ``a`` is a typed 1-D buffer and ``i`` is used
    for nothing but reading ``a[i]`` in that loop.
"""

from __future__ import annotations

import ast
import math
import operator
from typing import List, Optional

from .models import TypeInfo
from .prover import ProvenTypes, is_range_call


# ==================================================================
# Constant folding
# ==================================================================

_CONST_TYPES = (int, float, str, bytes, bool, complex)

# Binary/comparison operators are dispatched straight to the ``operator``
# module so folding never needs to evaluate untrusted input via ``eval``.
# ``operator`` mirrors CPython semantics exactly for the builtin numeric,
# string and sequence types that constant folding operates on.
_BINOP_HANDLERS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_COMPARE_HANDLERS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}

_MAX_BITS = 256
_MAX_LENGTH = 4096
_MISSING = object()


def _const_value(node: ast.AST):
    """Value of a literal (with an optional minus sign), else ``_MISSING``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, _CONST_TYPES):
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and type(node.operand.value) in (int, float)
    ):
        return -node.operand.value
    return _MISSING


def _literal(value, like: ast.AST) -> Optional[ast.AST]:
    """AST literal for a folded *value*, or None when it must not be folded.

    Negative numbers become ``USub(positive)``: a bare negative ``Constant``
    prints without parentheses, which turns ``(-1) ** n`` into ``-1 ** n``.
    """
    if isinstance(value, bool):
        node: ast.AST = ast.Constant(value)
    elif isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, int) and value.bit_length() > _MAX_BITS:
            return None
        if math.copysign(1, value) < 0:
            node = ast.UnaryOp(ast.USub(), ast.Constant(-value))
        else:
            node = ast.Constant(value)
    elif isinstance(value, (str, bytes)) and len(value) <= _MAX_LENGTH:
        node = ast.Constant(value)
    else:
        return None
    return ast.fix_missing_locations(ast.copy_location(node, like))


def _cheap(op: ast.operator, left, right) -> bool:
    """Refuse operations whose mere evaluation could take ages."""
    if isinstance(op, ast.Pow) and isinstance(left, int) and isinstance(right, int):
        return left.bit_length() * abs(right) <= _MAX_BITS
    if isinstance(op, ast.Mult):
        for seq, n in ((left, right), (right, left)):
            if isinstance(seq, (str, bytes)) and isinstance(n, int):
                return len(seq) * n <= _MAX_LENGTH
    if isinstance(op, ast.Mod) and isinstance(left, (str, bytes)):
        return False  # "%1000000d" % 1
    return True


class _ConstantFolder(ast.NodeTransformer):
    """Fold pure-literal expressions into their computed value."""

    def visit_match_case(self, node):  # patterns have a grammar of their own
        if node.guard is not None:
            node.guard = self.visit(node.guard)
        node.body = [self.visit(s) for s in node.body]
        return node

    def visit_Expr(self, node: ast.Expr) -> ast.AST:
        # "a" + "b" on a line of its own would turn into a docstring.
        return node if isinstance(node.value, ast.BinOp) else self.generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        node = self.generic_visit(node)
        left, right = _const_value(node.left), _const_value(node.right)
        handler = _BINOP_HANDLERS.get(type(node.op))
        if handler is None or left is _MISSING or right is _MISSING:
            return node
        if not _cheap(node.op, left, right):
            return node
        try:
            return _literal(handler(left, right), node) or node
        except Exception:
            return node  # raises at run time, exactly as written

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        node = self.generic_visit(node)
        value = _const_value(node.operand)
        if type(value) in (int, float) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return _literal(-value if isinstance(node.op, ast.USub) else value, node) or node
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        node = self.generic_visit(node)
        values = [_const_value(v) for v in (node.left, *node.comparators)]
        if _MISSING in values or any(type(o) not in _COMPARE_HANDLERS for o in node.ops):
            return node
        try:
            result = all(
                _COMPARE_HANDLERS[type(op)](a, b)
                for op, a, b in zip(node.ops, values, values[1:])
            )
        except Exception:
            return node
        return ast.copy_location(ast.Constant(value=result), node)


def fold_constants(tree: ast.Module) -> ast.Module:
    """Fold pure-literal sub-expressions throughout the module."""
    tree = _ConstantFolder().visit(tree)
    ast.fix_missing_locations(tree)
    return tree


# ==================================================================
# Dead-store elimination
# ==================================================================

def _literal_store(stmt: ast.AST) -> Optional[str]:
    """Name assigned by a plain ``name = <literal>`` statement, else None."""
    if (
        isinstance(stmt, ast.Assign)
        and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name)
        and _const_value(stmt.value) is not _MISSING
    ):
        return stmt.targets[0].id
    return None


def _clean_block(body: list) -> list:
    """Drop a literal store directly followed by a literal store to the same
    name.  Any other right-hand side might read the first value, if only
    through a function it calls."""
    return [
        s
        for s, following in zip(body, [*body[1:], None])
        if not (_literal_store(s) and _literal_store(s) == _literal_store(following))
    ]


_BLOCK_FIELDS = ("body", "orelse", "finalbody")


def eliminate_dead_stores(tree: ast.Module) -> ast.Module:
    tree.body = _clean_block(tree.body)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            continue  # a metaclass (Enum) may observe every store
        for field in _BLOCK_FIELDS:
            blk = getattr(node, field, None)
            if isinstance(blk, list):
                setattr(node, field, _clean_block(blk))
    ast.fix_missing_locations(tree)
    return tree


# ==================================================================
# Direct iteration
# ==================================================================

class _IterativeLoops(ast.NodeTransformer):
    def __init__(self, types: ProvenTypes) -> None:
        self.types = types
        self.func: Optional[ast.AST] = None
        self.count = 0

    def _function(self, node):
        saved, self.func = self.func, node
        node = self.generic_visit(node)
        self.func = saved
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = _function

    def _array_of(self, node: ast.For) -> Optional[str]:
        """The buffer enumerated by ``range(len(a))`` / ``range(a.shape[0])``."""
        if not is_range_call(node.iter) or len(node.iter.args) != 1:
            return None
        arg = node.iter.args[0]
        array = None
        if isinstance(arg, ast.Call) and len(arg.args) == 1:
            if isinstance(arg.func, ast.Name) and arg.func.id == "len":
                array = arg.args[0]
        elif isinstance(arg, ast.Subscript) and isinstance(arg.value, ast.Attribute):
            if arg.value.attr == "shape" and _const_value(arg.slice) == 0:
                array = arg.value.value
        if isinstance(array, ast.Name):
            if self.func._ptp_facts.kinds.get(array.id) == "mv1":
                return array.id
        return None

    def visit_For(self, node: ast.For) -> ast.AST:
        node = self.generic_visit(node)
        if self.func is None or not isinstance(node.target, ast.Name):
            return node
        array = self._array_of(node)
        facts = self.func._ptp_facts
        i = node.target.id
        if array is None or facts.kinds.get(i) != "index":
            return node

        def names(root):
            return [n for n in ast.walk(root) if isinstance(n, ast.Name)]

        # ``i`` must not exist outside of the ``a[i]`` reads of this loop, and
        # the loop must neither rebind the buffer nor write to it.
        reads = [
            n
            for s in node.body
            for n in ast.walk(s)
            if isinstance(n, ast.Subscript)
            and isinstance(n.ctx, ast.Load)
            and isinstance(n.value, ast.Name)
            and n.value.id == array
            and isinstance(n.slice, ast.Name)
            and n.slice.id == i
        ]
        inside = [n for s in node.body for n in names(s)]
        if (
            not reads
            or node.orelse
            or sum(n.id == i for n in names(self.func)) != len(reads) + 1
            or sum(n.id == array for n in inside) != len(reads)
        ):
            return node

        self.count += 1
        fresh = f"_pv{self.count}"
        ids = {id(r) for r in reads}

        class Swap(ast.NodeTransformer):
            def visit_Subscript(self, sub):
                if id(sub) in ids:
                    return ast.copy_location(ast.Name(fresh, ast.Load()), sub)
                return self.generic_visit(sub)

        node.body = [Swap().visit(s) for s in node.body]
        node.target = ast.copy_location(ast.Name(fresh, ast.Store()), node.target)
        node.iter = ast.copy_location(ast.Name(array, ast.Load()), node.iter)
        facts.kinds[fresh] = "float"
        facts.infos[fresh] = TypeInfo("double", f"element of '{array}'")
        del facts.kinds[i], facts.infos[i]
        return node


def iterative_loops(tree: ast.Module, types: ProvenTypes) -> ast.Module:
    """Rewrite index loops over typed buffers into direct iteration."""
    tree = _IterativeLoops(types).visit(tree)
    ast.fix_missing_locations(tree)
    return tree
