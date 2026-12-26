"""Access to arrays without checking every index.

The body for arrays (:mod:`pytopyx.arrays`) checks each index like Python
does.  Most of these checks can be done once, before the first loop: the
counter of ``range(n)`` stays inside ``a`` if ``n <= a.shape[0]``.  So the body
gets a *twin* for contiguous arrays that runs if all such conditions hold on
entry.  Otherwise the ordinary checks remain, with the same results.

:class:`_Proof` finds the conditions.  It bounds an index by polynomials of
what is known on entry: int arguments and the dimensions of array arguments.
"""

from __future__ import annotations

import ast
import copy
from typing import Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from .prover import _CTYPE, SMALL, FunctionFacts, _Rename, const_int

#: name of the C module that holds the compiler directives.
CYTHON = "_ptp_cython"
#: more conditions than this are not worth checking.
MAX_CONDITIONS = 12
#: sums of a few numbers below 2**31 and one product of them fit 64 bits.
_MAX_FACTOR = 1000

#: an int argument ``(name, -1)`` or a dimension ``(array, axis)``
Symbol = Tuple[str, int]
#: monomial -> coefficient, sorted; the empty monomial is the constant.
Poly = Tuple[Tuple[Tuple[Symbol, ...], int], ...]
#: a bound that holds if all these polynomials are not negative.
Bound = Tuple[Poly, FrozenSet[Poly]]

_NONE: FrozenSet[Poly] = frozenset()


def _poly(terms: Dict[Tuple[Symbol, ...], int]) -> Poly:
    return tuple(sorted((m, c) for m, c in terms.items() if c))


def _const(value: int) -> Poly:
    return _poly({(): value})


def _add(a: Poly, b: Poly, sign: int = 1) -> Poly:
    out = dict(a)
    for m, c in b:
        out[m] = out.get(m, 0) + sign * c
    return _poly(out)


def _mul(a: Poly, b: Poly) -> Poly:
    out: Dict[Tuple[Symbol, ...], int] = {}
    for m, c in a:
        for n, d in b:
            key = tuple(sorted(m + n))
            out[key] = out.get(key, 0) + c * d
    return _poly(out)


def _remote(conditions: Iterable[Poly]) -> bool:
    """Is a size of 2**31 - 1 asked for?  An index is known to be smaller than
    that in small arrays, but it is no use to compare with it."""
    return any(dict(p).get((), 0) <= -SMALL // 2 for p in conditions)


def _holds(p: Poly) -> Optional[FrozenSet[Poly]]:
    """What has to be checked for ``p >= 0``; None if it cannot be so."""
    constant = dict(p).get((), 0)
    rest = [(m, c) for m, c in p if m]
    sizes = all(axis >= 0 for m, _ in rest for _, axis in m)  # never negative
    if constant >= 0 and sizes and all(c > 0 for _, c in rest):
        return _NONE
    if constant < 0 and sizes and all(c < 0 for _, c in rest):
        return None
    products = sum(abs(c) for m, c in rest if len(m) == 2)
    if (
        any(len(m) > 2 for m, _ in rest) or products > 1 or abs(constant) > SMALL
        or any(abs(c) > _MAX_FACTOR for _, c in rest) or len(rest) > 6
    ):
        return None
    return frozenset({p})


def _best(bounds: Iterable[Bound]) -> List[Bound]:
    """The bounds that need the fewest conditions."""
    return sorted(set(bounds), key=lambda b: (len(b[1]), b))[:4]


class _Proof:
    """Bounds of the indexes in the body analysed by *prover*."""

    def __init__(self, prover, ints: Dict[str, str], views: Dict[str, str]) -> None:
        self.p = prover
        #: int argument -> the C variable that holds the same number.
        self.ints = ints
        #: array argument -> its view.
        self.views = views
        self._memo: Dict[Tuple[str, int], List[Bound]] = {}
        self._active: Set[Tuple[str, int]] = set()

    # -- bounds of expressions: *side* is 1 for upper, -1 for lower ones -------
    def bounds(self, node: ast.AST, side: int) -> List[Bound]:
        value = const_int(node)
        if value is not None:
            return [(_const(value), _NONE)]
        out = self._structural(node, side)
        known = self.p.bounds_of(node)
        if known is not None and abs(known[side > 0]) <= SMALL:
            out = [*out, (_const(known[side > 0]), _NONE)]
        return _best(out)

    def _structural(self, node: ast.AST, side: int) -> List[Bound]:
        if isinstance(node, ast.Name):
            return self._name(node.id, side)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            if isinstance(node.op, ast.UAdd):
                return self.bounds(node.operand, side)
            return [(_add((), p, -1), r) for p, r in self.bounds(node.operand, -side)]
        if isinstance(node, ast.BinOp):
            return self._binop(node, side)
        if isinstance(node, ast.IfExp):
            return self._cover([
                self.bounds(node.body, side), self.bounds(node.orelse, side)], side)
        if isinstance(node, ast.Subscript) and self.p._shape_of_buffer(node):
            return self.size(node.value.value, const_int(node.slice), side)
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and self.p._builtin(node.func.id) and node.args and not node.keywords
            and not any(isinstance(a, ast.Starred) for a in node.args)
        ):
            if node.func.id == "len" and self.p.is_view(node.args[0]):
                return self.size(node.args[0], 0, side)
            if node.func.id in ("min", "max") and len(node.args) > 1:
                parts = [self.bounds(a, side) for a in node.args]
                if (node.func.id == "min") == (side > 0):
                    # Any of them will do, provided all are ints.
                    if all(self.p.kind(a) == "int" for a in node.args):
                        return [b for part in parts for b in part]
                    return []
                return self._cover(parts, side)
        return []

    def _binop(self, node: ast.BinOp, side: int) -> List[Bound]:
        op, left, right = node.op, node.left, node.right
        if isinstance(op, (ast.Add, ast.Sub)):
            sign = 1 if isinstance(op, ast.Add) else -1
            return [
                (_add(a, b, sign), r | s)
                for a, r in self.bounds(left, side)
                for b, s in self.bounds(right, side * sign)
            ]
        if isinstance(op, ast.Mult):
            need = self._both(self.not_negative(left), self.not_negative(right))
            if need is None:
                return []
            if side < 0:
                return [(_const(0), need)]
            return [
                (_mul(a, b), r | s | need)
                for a, r in self.bounds(left, 1) for b, s in self.bounds(right, 1)
            ]
        if self.p.kind(left) != "int":
            return []
        if isinstance(op, ast.Mod):
            need = self.not_negative(right)
            if need is None:
                return []
            if side < 0:
                return [(_const(0), need)]
            return [(_add(b, _const(-1)), s | need) for b, s in self.bounds(right, 1)]
        if isinstance(op, ast.FloorDiv) and (const_int(right) or 0) > 0:
            need = self.not_negative(left)
            if need is not None:
                if side < 0:
                    return [(_const(0), need)]
                return [(a, r | need) for a, r in self.bounds(left, 1)]
        return []

    @staticmethod
    def _both(a, b):
        return None if a is None or b is None else a | b

    def not_negative(self, node: ast.AST) -> Optional[FrozenSet[Poly]]:
        """What has to be checked for ``node >= 0``, None if not provable."""
        return self._cheapest(
            self._both(_holds(p), r) for p, r in self.bounds(node, -1))

    @staticmethod
    def _cheapest(options) -> Optional[FrozenSet[Poly]]:
        found = [o for o in options if o is not None]
        return min(found, key=lambda o: (_remote(o), len(o), sorted(o))) if found else None

    def _cover(self, parts: List[List[Bound]], side: int) -> List[Bound]:
        """Bounds that hold for each of several values."""
        if len(parts) == 1:
            return parts[0]
        out = []
        for bound, need in {b for part in parts for b in part}:
            for part in parts:
                need = self._both(need, self._cheapest(
                    self._both(_holds(_add(bound, p, -1) if side > 0 else _add(p, bound, -1)), r)
                    for p, r in part
                ))
                if need is None:
                    break
            else:
                out.append((bound, need))
        return _best(out)

    # -- names -----------------------------------------------------------------
    def _name(self, name: str, side: int) -> List[Bound]:
        p = self.p
        cvar = self.ints.get(name)
        if cvar is not None:
            return [(_poly({((cvar, -1),): 1}), _NONE)]
        if name in p.exact or name in p.checked or p.env.get(name) not in (
            "int", "index", "long"
        ):
            return []
        key = name, side
        if key in self._memo:
            return self._memo[key]
        if key in self._active:
            return []
        self._active.add(key)
        parts = []
        for v in p.bindings[name]:
            if isinstance(v, ast.For):
                parts.append(self._loop(v, side))
                continue
            step = p._step(name, v)
            if step is None:
                parts += [self.bounds(x, side) for x in p._new_values(name, v)]
            elif step[side > 0] * side > 0:
                parts.append([])
        self._active.discard(key)
        out = self._cover(parts, side) if parts and all(parts) else []
        if not self._active:  # complete only without unfinished names
            self._memo[key] = out
        return out

    def _loop(self, loop: ast.For, side: int) -> List[Bound]:
        args = loop.iter.args
        start = args[0] if len(args) > 1 else ast.Constant(0)
        stop = args[1] if len(args) > 1 else args[0]
        step = const_int(args[2]) if len(args) == 3 else 1
        if not step:
            return []
        if (step > 0) != (side > 0):
            return self.bounds(start, side)
        return [(_add(b, _const(-side)), r) for b, r in self.bounds(stop, side)]

    # -- arrays ----------------------------------------------------------------
    def size(self, array: ast.Name, axis: int, side: int) -> List[Bound]:
        """Bounds of a dimension of a typed array."""
        p = self.p
        if array.id in p.checked:
            return [(_poly({((array.id, axis),): 1}), _NONE)]
        # All bindings of an array are known here, None only marks an object.
        values = [v for v in p.bindings.get(array.id, ()) if v is not None]
        if len(values) != 1:
            return []
        value = values[0]
        if isinstance(value, ast.Name):  # view = array
            return self.size(value, axis, side) if value.id != array.id else []
        if not isinstance(value, ast.Call):
            return []
        f = value.func
        name = f.attr if isinstance(f, ast.Attribute) else p.owner.resolver.numpy_direct_name(f.id)
        if name == "copy":
            source = f.value if isinstance(f, ast.Attribute) else None
        elif name in ("zeros_like", "ones_like", "empty_like"):
            source = value.args[0]
        else:
            shape = value.args[0]
            parts = shape.elts if isinstance(shape, (ast.Tuple, ast.List)) else [shape]
            return self.bounds(parts[axis], side)
        if not isinstance(source, ast.Name) or source.id == array.id:
            return []
        # An array argument is known by the name of its view.
        view = self.views.get(source.id, source.id)
        return self.size(ast.Name(view, ast.Load()), axis, side)

    def access(self, node: ast.Subscript) -> Optional[FrozenSet[Poly]]:
        """What has to be checked for the index of *node* to be inside."""
        parts = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        need: Optional[FrozenSet[Poly]] = _NONE
        for axis, part in enumerate(parts):
            fits = self._cheapest(
                self._both(_holds(_add(_add(size, top, -1), _const(-1))), r | s)
                for size, r in self.size(node.value, axis, -1)
                for top, s in self.bounds(part, 1)
            )
            need = self._both(need, self._both(self.not_negative(part), fits))
            if need is None:
                return None
        return need

    def guarded(self, node: ast.AST, index: ast.AST) -> bool:
        """Does a condition around *node* look at the index?  Then it probably
        would not fit otherwise."""
        names = {n.id for n in ast.walk(index) if isinstance(n, ast.Name)}
        child, parent = node, self.p.parent.get(id(node))
        while parent is not None:
            tests: List[ast.AST] = []
            if isinstance(parent, (ast.If, ast.While, ast.IfExp)):
                if child is not parent.test:
                    tests = [parent.test]
            elif isinstance(parent, ast.BoolOp):
                tests = parent.values[:parent.values.index(child)]
            if any(
                isinstance(n, ast.Name) and n.id in names for t in tests for n in ast.walk(t)
            ):
                return True
            child, parent = parent, self.p.parent.get(id(parent))
        return False


def _reduced(conditions: Iterable[Poly]) -> Set[Poly]:
    """Drop conditions that follow from another one: ``x >= 2`` from ``x >= 3``."""
    strictest: Dict[Poly, int] = {}
    for p in conditions:
        rest = tuple((m, c) for m, c in p if m)
        constant = dict(p).get((), 0)
        strictest[rest] = min(constant, strictest.get(rest, constant))
    return {_add(rest, _const(c)) for rest, c in strictest.items()}


def prove(prover, ints: Dict[str, str], views: Dict[str, str]) -> Optional[Set[Poly]]:
    """Mark the array accesses whose index needs no check and return the
    conditions for that; None if there is nothing to gain."""
    proof = _Proof(prover, ints, views)
    found = []
    conditions: Set[Poly] = set()
    for n, _ in prover.nodes:
        if isinstance(n, ast.Subscript) and prover.is_view(n.value):
            need = proof.access(n)
            if need is not None:
                found.append((n, need, proof.guarded(n, n.slice)))
                if not found[-1][2]:
                    conditions |= need
    looped = False
    for n, need, guarded in found:
        if guarded and not need <= conditions:
            continue
        n._ptp_inside = True
        looped = looped or prover._weight(n) >= 5
    conditions = _reduced(conditions)
    return conditions if looped and len(conditions) <= MAX_CONDITIONS else None


# ----------------------------------------------------------------------
# The twin
# ----------------------------------------------------------------------

def _state(node: ast.AST, views: Set[str]) -> int:
    """0 if *node* indexes nothing, 1 if no index needs a check, else 2."""
    out = 0
    for n in ast.walk(node):
        if not isinstance(n, ast.Subscript):
            continue
        v = n.value
        if isinstance(v, ast.Attribute) and v.attr == "shape":
            if isinstance(v.value, ast.Name) and v.value.id in views:
                continue
        if not (
            getattr(n, "_ptp_inside", False) and isinstance(v, ast.Name) and v.id in views
        ):
            return 2
        out = 1
    return out


def _unchecked(stmts: List[ast.stmt], views: Set[str]) -> List[ast.stmt]:
    """Put the statements that need no checks under compiler directives."""
    out: List[ast.stmt] = []
    group: List[ast.stmt] = []

    def close() -> None:
        if any(_state(s, views) for s in group):
            items = [
                ast.withitem(ast.parse(f"{CYTHON}.{d}(False)", mode="eval").body, None)
                for d in ("boundscheck", "wraparound")
            ]
            out.append(ast.With(items, list(group)))
        else:
            out.extend(group)
        group.clear()

    for s in stmts:
        if _state(s, views) < 2:
            group.append(s)
            continue
        close()
        for part in (s, *getattr(s, "handlers", ()), *getattr(s, "cases", ())):
            for field in ("body", "orelse", "finalbody"):
                inner = getattr(part, field, None)
                if isinstance(inner, list) and inner:
                    setattr(part, field, _unchecked(inner, views))
        out.append(s)
    close()
    return out


def _expression(p: Poly, names: Dict[str, str]) -> str:
    """The condition ``p >= 0`` with only positive terms on both sides."""
    sides: Dict[bool, List[str]] = {False: [], True: []}
    for m, c in p:
        factors = [
            names.get(n, n) + (f".shape[{axis}]" if axis >= 0 else "") for n, axis in m
        ]
        if abs(c) != 1 or not m:
            factors.append(str(abs(c)))
        sides[c > 0].append(" * ".join(factors))
    return " <= ".join(" + ".join(sides[k]) or "0" for k in (False, True))


def make_twin(fast, conditions: Set[Poly], unique) -> None:
    """Give *fast*, whose body is ready, a twin for contiguous arrays."""
    facts: FunctionFacts = fast.facts
    names = {
        n: unique("__d".join(n.rsplit("__a", 1)) if "__a" in n else n + "__d")
        for n, k in facts.kinds.items() if "[" in _CTYPE[k]
    }
    node = copy.deepcopy(fast.node)
    _Rename(names).visit(ast.Module(node.body, []))
    twin = type(fast)(node, FunctionFacts(node, facts.qual))
    new = twin.facts
    for field in ("shadow", "is_nested", "checked"):
        setattr(new, field, getattr(facts, field))
    new.shadow = facts.shadow | set(names.values())
    new.kinds = {names.get(n, n): "d" + k if n in names else k for n, k in facts.kinds.items()}
    new.intervals = dict(facts.intervals)
    new.lengths = {names[c]: SMALL for c, _ in fast.checks.values() if c in names}
    twin.falls_through = fast.falls_through
    twin.checks = {
        n: (names.get(c, c), "_ptp_is_dense({0})" if c in names else "")
        for n, (c, _) in fast.checks.items()
    }
    twin.renamed = {names[c]: fast.renamed[c] for c in names if c in fast.renamed}
    ints = sorted({n for p in conditions for m, _ in p for n, axis in m if axis < 0})
    twin.conditions = [
        *(f"{-SMALL} <= {n} <= {SMALL}" for n in ints),
        *(_expression(p, names) for p in sorted(conditions)),
    ]
    at = 1 if ast.get_docstring(node, clean=False) is not None else 0
    node.body[at:] = _unchecked(node.body[at:], set(names.values()))
    fast.twin = twin
