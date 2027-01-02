"""``match`` statements, written as ``if`` statements.

Cython knows ``match`` since 3.3 only, and there a variable that is assigned in
two ``case`` blocks crashes the process.  So the statement is replaced before
anything else looks at the module.  The helpers of :func:`support` test and take
apart the subject like the interpreter does.
"""

from __future__ import annotations

import ast
import builtins
import re
from typing import Callable, List, Optional, Tuple

from .prover import _NAMESPACE_CALLS, copy_tree

_SEQUENCE = "_ptp_match_sequence"
_LENGTH = "_ptp_match_length"
_MAPPING = "_ptp_match_mapping"
_IS_MAPPING = "_ptp_is_mapping"
_CLASS = "_ptp_match_class"
_TYPE = "_ptp_match_type"
HELPERS = frozenset({_SEQUENCE, _LENGTH, _MAPPING, _IS_MAPPING, _CLASS, _TYPE})

_SUPPORT = '''\
cdef extern from *:
    """
    #define _ptp_is_sequence(x) PyType_HasFeature(Py_TYPE(x), 1UL << 5)
    #define _ptp_is_mapping(x) PyType_HasFeature(Py_TYPE(x), 1UL << 6)
    #define _ptp_matches_itself(t) PyType_HasFeature((PyTypeObject *)(t), 1UL << 22)
    """
    bint _ptp_is_sequence(object) noexcept
    bint _ptp_is_mapping(object) noexcept
    bint _ptp_matches_itself(object) noexcept

cdef object _ptp_missing = object()

cdef bint _ptp_match_length(object x, Py_ssize_t size, bint more) except -1:
    """Is *x* a sequence of *size* items (or *more*)?"""
    if not _ptp_is_sequence(x):
        return False
    if more:
        return size == 0 or len(x) >= size
    return len(x) == size

cdef object _ptp_match_sequence(object x, Py_ssize_t before, Py_ssize_t after, int star):
    """The items of a sequence of the right length.  *star*: 0 without a
    ``*name``, 1 if what it stands for is not used, 2 if it is."""
    cdef Py_ssize_t i, n
    if not _ptp_match_length(x, before + after, star != 0):
        return None
    if star == 1:
        n = len(x)
        items = []
        for i in range(before):
            items.append(x[i])
        for i in range(after):
            items.append(x[n - after + i])
        return tuple(items)
    if star == 0 and type(x) is tuple:
        return x
    items = []
    for item in x:
        items.append(item)
    n = len(items)
    if star == 0:
        if n > before:
            raise ValueError(f"too many values to unpack (expected {before})")
        if n < before:
            raise ValueError(f"not enough values to unpack (expected {before}, got {n})")
        return tuple(items)
    if n < before + after:
        raise ValueError(
            f"not enough values to unpack (expected at least {before + after}, got {n})")
    return (*items[:before], items[before:n - after], *items[n - after:])

cdef object _ptp_match_mapping(object x, object keys, bint rest):
    """The values of *keys* and, if wanted, a dict of everything else."""
    if not _ptp_is_mapping(x) or (keys and len(x) < len(keys)):
        return None
    values = []
    if keys:
        if len(keys) > 1 and len(set(keys)) < len(keys):
            for i, key in enumerate(keys):
                if key in keys[:i]:
                    raise ValueError(f"mapping pattern checks duplicate key ({key!r})")
        get = x.get
        for key in keys:
            value = get(key, _ptp_missing)
            if value is _ptp_missing:
                return None
            values.append(value)
    if rest:
        others = dict(x)
        for key in keys:
            del others[key]
        values.append(others)
    return tuple(values)

cdef bint _ptp_match_type(object x, object cls) except -1:
    if not isinstance(cls, type):
        raise TypeError("called match pattern must be a class")
    return isinstance(x, cls)

cdef object _ptp_match_class(object x, object cls, Py_ssize_t count, object names):
    """The values for *count* positional patterns and the attributes *names*."""
    if not _ptp_match_type(x, cls):
        return None
    cdef Py_ssize_t allowed
    values = []
    if count:
        args = getattr(cls, "__match_args__", _ptp_missing)
        itself = args is _ptp_missing and _ptp_matches_itself(cls)
        if args is _ptp_missing:
            args = ()
        elif type(args) is not tuple:
            raise TypeError(f"{cls.__name__}.__match_args__ must be a tuple "
                            f"(got {type(args).__name__})")
        allowed = 1 if itself else len(args)
        if allowed < count:
            raise TypeError(f"{cls.__name__}() accepts {allowed} positional sub-pattern"
                            f"{'' if allowed == 1 else 's'} ({count} given)")
        if itself:
            values.append(x)
        else:
            names = args[:count] + names
    for i, name in enumerate(names):
        if type(name) is not str:
            raise TypeError(
                f"__match_args__ elements must be strings (got {type(name).__name__})")
        if count and name in names[:i]:
            raise TypeError(
                f"{cls.__name__}() got multiple sub-patterns for attribute {name!r}")
        value = getattr(x, name, _ptp_missing)
        if value is _ptp_missing:
            return None
        values.append(value)
    return tuple(values)
'''

_BUILTINS = re.compile(
    r"\b(?:len|type|isinstance|getattr|range|enumerate|object|list|tuple|dict|set"
    r"|ValueError|TypeError)(?=\()|(?:(?<= is )|(?<= is not ))(?:tuple|str)\b|(?<=cls, )type\b")


def support(is_builtin: Callable[[str], bool]) -> str:
    """The helpers, for a module that may have a ``len`` of its own."""
    text = _BUILTINS.sub(
        lambda m: m[0] if is_builtin(m[0]) else f"_ptp_builtins.{m[0]}", _SUPPORT)
    return "import builtins as _ptp_builtins\n" + text if "_ptp_builtins" in text else text


#: ``else: if`` nests in the output, and Python refuses to read 100 levels.
_MAX_CHAIN = 20


def lower_match(tree: ast.Module) -> ast.Module:
    """Replace every ``match`` statement of the module."""
    if hasattr(ast, "Match") and any(isinstance(n, ast.Match) for n in ast.walk(tree)):
        tree = _MatchRewriter().visit(tree)
        ast.fix_missing_locations(tree)
    return tree


def _load(name: str) -> ast.Name:
    return ast.Name(name, ast.Load())


def _store(name: str, value: ast.expr) -> ast.stmt:
    return ast.Assign([ast.Name(name, ast.Store())], value)


def _nothing(names: List[str]) -> ast.stmt:
    return ast.Assign([ast.Name(n, ast.Store()) for n in names], ast.Constant(None))


def _call(name: str, *args: ast.expr) -> ast.Call:
    return ast.Call(_load(name), list(args), [])


def _both(tests: List[ast.expr]) -> ast.expr:
    if not tests:
        return ast.Constant(True)
    return tests[0] if len(tests) == 1 else ast.BoolOp(ast.And(), tests)


def _is_none(name: str, negate: bool = False) -> ast.expr:
    return ast.Compare(
        _load(name), [ast.IsNot() if negate else ast.Is()], [ast.Constant(None)])


def _item(name: str, index: int) -> ast.expr:
    return ast.Subscript(_load(name), ast.Constant(index), ast.Load())


def _ignores(p: ast.AST) -> bool:
    """``_`` or ``*_``"""
    return getattr(p, "pattern", None) is None and getattr(p, "name", "") is None


def _is_flat(p: ast.AST) -> bool:
    """Is one expression enough to test *p*?"""
    if isinstance(p, (ast.MatchValue, ast.MatchSingleton)):
        return True
    if isinstance(p, ast.MatchAs):
        return p.name is None and (p.pattern is None or _is_flat(p.pattern))
    if isinstance(p, ast.MatchOr):
        return all(map(_is_flat, p.patterns))
    if isinstance(p, ast.MatchSequence):
        return all(map(_ignores, p.patterns))
    if isinstance(p, ast.MatchMapping):
        return not p.keys and p.rest is None
    return not (p.patterns or p.kwd_patterns)


class _Case:
    """One pattern: statements that take the subject apart, then tests, then
    the names to bind if all of them are true."""

    def __init__(self, new_name: Callable[[], str]) -> None:
        self.new_name = new_name
        self.steps: List[ast.stmt] = []
        self.tests: List[ast.expr] = []
        self.names: List[Tuple[str, ast.expr]] = []

    def _take(self, parts: ast.expr) -> str:
        """Variable for the *parts* of a subject, None if it does not match.
        They are only looked at if the tests before them were true."""
        name = self.new_name()
        if self.tests:
            parts = ast.IfExp(_both(self.tests), parts, ast.Constant(None))
        self.steps.append(_store(name, parts))
        self.tests = [_is_none(name, negate=True)]
        return name

    def add(self, p: ast.AST, value: ast.expr) -> None:
        value = copy_tree(value)
        if isinstance(p, ast.MatchValue):
            self.tests.append(ast.Compare(value, [ast.Eq()], [p.value]))
        elif isinstance(p, ast.MatchSingleton):
            self.tests.append(ast.Compare(value, [ast.Is()], [ast.Constant(p.value)]))
        elif isinstance(p, ast.MatchAs):
            if p.pattern is not None:
                self.add(p.pattern, value)
            if p.name is not None:
                self.names.append((p.name, value))
        elif isinstance(p, ast.MatchOr):
            self._any_of(p.patterns, value)
        elif isinstance(p, ast.MatchSequence):
            self._sequence(p.patterns, value)
        elif isinstance(p, ast.MatchMapping):
            if _is_flat(p):
                self.tests.append(_call(_IS_MAPPING, value))
                return
            name = self._take(_call(
                _MAPPING, value, ast.Tuple(p.keys, ast.Load()), ast.Constant(p.rest is not None)))
            for i, q in enumerate(p.patterns):
                self.add(q, _item(name, i))
            if p.rest is not None:
                self.names.append((p.rest, _item(name, len(p.keys))))
        else:
            if _is_flat(p):
                self.tests.append(_call(_TYPE, value, p.cls))
                return
            attributes = ast.Tuple([ast.Constant(a) for a in p.kwd_attrs], ast.Load())
            name = self._take(_call(
                _CLASS, value, p.cls, ast.Constant(len(p.patterns)), attributes))
            for i, q in enumerate([*p.patterns, *p.kwd_patterns]):
                self.add(q, _item(name, i))

    def _sequence(self, patterns: List[ast.AST], value: ast.expr) -> None:
        star = next((i for i, q in enumerate(patterns) if isinstance(q, ast.MatchStar)), None)
        before = len(patterns) if star is None else star
        after = len(patterns) - before - (star is not None)
        if all(map(_ignores, patterns)):
            self.tests.append(_call(
                _LENGTH, value, ast.Constant(before + after), ast.Constant(star is not None)))
            return
        unused = star is not None and _ignores(patterns[star])
        mode = 0 if star is None else 1 if unused else 2
        name = self._take(_call(
            _SEQUENCE, value, ast.Constant(before), ast.Constant(after), ast.Constant(mode)))
        items = [q for i, q in enumerate(patterns) if not (unused and i == star)]
        for i, q in enumerate(items):
            if isinstance(q, ast.MatchStar):
                self.names.append((q.name, _item(name, i)))
            else:
                self.add(q, _item(name, i))

    def _any_of(self, patterns: List[ast.AST], value: ast.expr) -> None:
        if all(map(_is_flat, patterns)):
            tests = []
            for p in patterns:
                one = _Case(self.new_name)
                one.add(p, value)
                tests.append(_both(one.tests))
            self.tests.append(ast.BoolOp(ast.Or(), tests))
            return
        before = []
        if self.tests:  # they must not run once for every alternative
            before = [_is_none(self._take(ast.Constant(True)), negate=True)]
        found = self.new_name()
        self.steps.append(_store(found, ast.Constant(None)))
        names: List[str] = []
        for p in patterns:
            one = _Case(self.new_name)
            one.tests = [*copy_tree(before), _is_none(found)]
            one.add(p, value)
            bound = dict(one.names)
            names = names or list(bound)
            values = ast.Tuple([bound[n] for n in names], ast.Load())
            self.steps += one.steps
            self.steps.append(_store(found, ast.IfExp(_both(one.tests), values, _load(found))))
        self.tests = [_is_none(found, negate=True)]
        self.names += [(n, _item(found, i)) for i, n in enumerate(names)]


class _MatchRewriter(ast.NodeTransformer):
    def __init__(self) -> None:
        self.count = 0
        #: a new name in the scope being visited could be noticed.
        self.visible = True
        self.names: List[str] = []

    def _new_name(self) -> str:
        name = f"__ptp_match_{self.count}__"
        self.count += 1
        self.names.append(name)
        return name

    def _names_again(self) -> Callable[[], str]:
        """The names the cases before have used as well."""
        used = iter(self.names[1:])
        return lambda: next(used, None) or self._new_name()

    def _scope(self, node, visible: bool):
        outer, self.visible = self.visible, visible
        node = self.generic_visit(node)
        self.visible = outer
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        return self._scope(node, True)

    def _function(self, node) -> ast.AST:
        return self._scope(node, any(
            isinstance(n, ast.Name) and n.id in _NAMESPACE_CALLS for n in ast.walk(node)))

    visit_FunctionDef = visit_AsyncFunctionDef = _function

    def visit_Match(self, node) -> List[ast.stmt]:
        self.generic_visit(node)
        outer, self.names = self.names, []
        subject = self._new_name()
        taken = _store(subject, node.subject)
        cases = []
        for c in node.cases:
            case = _Case(self._names_again())
            case.add(c.pattern, _load(subject))
            cases.append((case, c.guard, c.body))
        # The subject does not live longer than in Python.
        free = self.names if _may_be_freed(node.subject) else self.names[1:]
        release = [_nothing(free)] if free else []
        out = [taken, *self._chains(cases, release if subject in free else [], release)]
        if self.visible:
            first = _nothing(self.names)
            last = ast.Delete([ast.Name(n, ast.Del()) for n in self.names])
            out = [first, ast.Try(out, [], [], [last])]
        self.names = outer
        for s in out:
            ast.copy_location(s, node)
        return out

    def _chains(self, cases, otherwise: List[ast.stmt], release: List[ast.stmt]):
        """The cases as ``if ... else`` chains.

        A chain ends after a ``case`` whose guard needs the names it binds: if
        the guard is false, the next chain goes on.  *done* tells whether a
        case was chosen."""
        chains: List[list] = [[]]
        for case, guard, body in cases:
            if guard is not None and not case.names:
                case.tests.append(guard)
                guard = None
            chains[-1].append((case, guard, body))
            if guard is not None or len(chains[-1]) == _MAX_CHAIN:
                chains.append([])
        if not chains[-1]:
            chains.pop()
        done: Optional[str] = self._new_name() if len(chains) > 1 else None
        out: List[ast.stmt] = [_store(done, ast.Constant(0))] if done else []
        for i, chain in enumerate(chains):
            last = i == len(chains) - 1
            stmts = copy_tree(otherwise) if last else []
            for case, guard, body in reversed(chain):
                body = [*copy_tree(release), *body]
                if not last:
                    body.insert(0, _store(done, ast.Constant(1)))
                if guard is not None:
                    body = [ast.If(guard, body, [])]
                body = [*(_store(n, v) for n, v in case.names), *body]
                if case.tests:
                    body = [ast.If(_both(case.tests), body, stmts)]
                stmts = [*case.steps, *body]
            out += stmts if i == 0 else [ast.If(ast.UnaryOp(ast.Not(), _load(done)), stmts, [])]
        return out


def _may_be_freed(subject: ast.expr) -> bool:
    """Is it an object that maybe nothing else refers to?"""
    if isinstance(subject, ast.Call) and isinstance(subject.func, ast.Name):
        return not hasattr(builtins, subject.func.id)
    return isinstance(subject, (ast.Call, ast.Await, ast.Attribute, ast.Tuple, ast.List))
