"""Find the imports of one module in its syntax tree.

Besides the names it matters how sure an import is:

* ``strict``   -- a statement at the top of the module; if the module is
  missing, the program cannot start;
* ``tolerant`` -- everything else: in a function, in ``try``, by name;
* ``hard``     -- runs whenever the module is loaded.  Contains the strict
  ones and those in blocks that are known to run.

Code that cannot run on this system is left out: ``if TYPE_CHECKING``, other
platforms, the ``__main__`` part of a library.
"""

from __future__ import annotations

import ast
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional, Set, Tuple

from .imports import resolve_relative

_CATCHES_IMPORT_ERROR = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
_METADATA_CALLS = {"version", "distribution", "metadata", "requires", "get_distribution"}


@dataclass
class Imports:
    strict: "Set[str]" = field(default_factory=set)
    tolerant: "Set[str]" = field(default_factory=set)
    hard: "Set[str]" = field(default_factory=set)
    #: ``import_module(name)`` with a computed name: the line and the package
    #: the name starts with, if that much is known
    unknown: "List[Tuple[int, str]]" = field(default_factory=list)
    #: strings passed to a call or assigned to a name, only for modules of the
    #: project: ``BeautifulSoup(x, "lxml")`` picks a package by its name
    strings: "Set[str]" = field(default_factory=set)
    #: packages whose version or metadata is asked for
    metadata: "Set[str]" = field(default_factory=set)


def _dotted(node: ast.AST) -> str:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


def _known(test: ast.AST, is_main: bool) -> "Optional[bool]":
    """The value of an ``if`` condition when it is the same on every run."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        value = _known(test.operand, is_main)
        return None if value is None else not value
    if isinstance(test, ast.BoolOp):
        values = [_known(v, is_main) for v in test.values]
        decisive = isinstance(test.op, ast.Or)
        if decisive in values:
            return decisive
        return None if None in values else not decisive
    if isinstance(test, ast.Constant):
        return bool(test.value)
    name = _dotted(test)
    if name in ("TYPE_CHECKING", "typing.TYPE_CHECKING", "t.TYPE_CHECKING"):
        return False
    if (isinstance(test, ast.Call) and _dotted(test.func) == "sys.platform.startswith"
            and len(test.args) == 1 and isinstance(test.args[0], ast.Constant)
            and isinstance(test.args[0].value, str)):
        return sys.platform.startswith(test.args[0].value)
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return None
    left, op = _dotted(test.left), test.ops[0]
    try:
        right = ast.literal_eval(test.comparators[0])
    except (ValueError, TypeError, SyntaxError):
        return None
    if left == "__name__" and right == "__main__" and isinstance(op, ast.Eq):
        return None if is_main else False
    actual = {"sys.platform": sys.platform, "os.name": os.name,
              "sys.version_info": tuple(sys.version_info[:3])}.get(left)
    if actual is None:
        return None
    try:
        if isinstance(op, ast.Eq):
            # ``sys.version_info == (3, 12)`` is always false; nobody means it.
            return actual == right if isinstance(actual, str) else None
        if isinstance(op, ast.NotEq):
            return actual != right if isinstance(actual, str) else None
        if isinstance(op, ast.In):
            return actual in right
        if isinstance(op, ast.NotIn):
            return actual not in right
        if isinstance(op, ast.Lt):
            return actual < right
        if isinstance(op, ast.LtE):
            return actual <= right
        if isinstance(op, ast.Gt):
            return actual > right
        if isinstance(op, ast.GtE):
            return actual >= right
    except TypeError:
        pass
    return None


def _tolerates_missing(stmt: ast.Try) -> bool:
    for handler in stmt.handlers:
        if handler.type is None:
            return True
        types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        if any(_dotted(t).split(".")[-1] in _CATCHES_IMPORT_ERROR for t in types):
            return True
    return False


def _walk(body: "List[ast.stmt]", hard: bool, is_main: bool) -> "Iterator[Tuple[ast.AST, bool]]":
    """All nodes that can run, with whether they run on every load."""
    for stmt in body:
        yield from _walk_node(stmt, hard, is_main)


def _walk_node(node: ast.AST, hard: bool, is_main: bool) -> "Iterator[Tuple[ast.AST, bool]]":
    yield node, hard
    if isinstance(node, ast.If):
        value = _known(node.test, is_main)
        yield from _walk_node(node.test, hard, is_main)
        if value is not False:
            yield from _walk(node.body, hard and value is True, is_main)
        if value is not True:
            yield from _walk(node.orelse, hard and value is False, is_main)
    elif isinstance(node, ast.Try):
        optional = _tolerates_missing(node)
        yield from _walk(node.body, hard and not optional, is_main)
        for handler in node.handlers:
            yield from _walk(handler.body, False, is_main)
        yield from _walk(node.orelse, hard and not optional, is_main)
        yield from _walk(node.finalbody, hard, is_main)
    else:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda,
                             ast.For, ast.While)):
            hard = False
        elif isinstance(node, ast.With) and any(
                isinstance(item.context_expr, ast.Call)
                and _dotted(item.context_expr.func).split(".")[-1] == "suppress"
                for item in node.items):
            hard = False
        for child in ast.iter_child_nodes(node):
            yield from _walk_node(child, hard, is_main)


def _named_module(call: ast.Call, path: "Optional[Path]") -> "Optional[str]":
    """The module of ``import_module("x")`` or ``__import__("x")``: a name,
    ``""`` when it is not a constant, ``None`` for any other call."""
    if _dotted(call.func).split(".")[-1] not in ("import_module", "__import__"):
        return None
    if not call.args:
        return None
    first = call.args[0]
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
        return ""
    name = first.value
    level = len(name) - len(name.lstrip("."))
    if level:
        package = call.args[1] if len(call.args) > 1 else next(
            (k.value for k in call.keywords if k.arg == "package"), None)
        if isinstance(package, ast.Constant) and isinstance(package.value, str):
            parts = package.value.split(".")
            name = ".".join([*parts[: len(parts) - level + 1], name[level:]])
        elif path is not None:
            name = resolve_relative(name[level:], level, path)
    return name if name and all(p.isidentifier() for p in name.split(".")) else ""


def _known_package(name: ast.AST, path: "Optional[Path]") -> str:
    """``plugins`` for ``f"plugins.{x}"`` and ``"plugins." + x``."""
    while isinstance(name, ast.BinOp):
        name = name.left
    if isinstance(name, ast.JoinedStr) and name.values:
        name = name.values[0]
    if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
        return ""
    package = name.value.rpartition(".")[0]
    level = len(name.value) - len(name.value.lstrip("."))
    if level and path is not None:
        package = resolve_relative(package.lstrip("."), level, path)
    return package if all(p.isidentifier() for p in package.split(".")) else ""


def scan(tree: ast.Module, path: "Optional[Path]", tolerant: bool = False,
         is_main: bool = True, project: bool = False) -> Imports:
    """The imports of a module.  *tolerant*: it was itself only reached by an
    optional import, so nothing in it can stop the build."""
    found = Imports()
    top = {id(stmt) for stmt in tree.body}
    for node, hard in _walk(tree.body, True, is_main):
        target = found.strict if id(node) in top and not tolerant else found.tolerant
        names: "List[str]" = []
        maybe: "List[str]" = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            base = node.module or ""
            if level:
                base = resolve_relative(base, level, path)
            if base:
                # ``from a import b``: b is a submodule or just a name in a, so
                # ``a.b`` may be missing without being an error.
                members = [f"{base}.{a.name}" for a in node.names if a.name != "*"]
                if node.module:
                    names, maybe = [base], members
                else:
                    names = members
        elif isinstance(node, ast.Call):
            named = _named_module(node, path)
            if named:
                maybe = [named]
            elif named == "":
                found.unknown.append((node.lineno, _known_package(node.args[0], path)))
            elif (_dotted(node.func).split(".")[-1] in _METADATA_CALLS and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                found.metadata.add(node.args[0].value)
        if project:
            values = ([*node.args, *(k.value for k in node.keywords)]
                      if isinstance(node, ast.Call)
                      else [node.value] if isinstance(node, ast.Assign) else [])
            found.strings.update(
                v.value for v in values
                if isinstance(v, ast.Constant) and isinstance(v.value, str))
        target.update(names)
        found.tolerant.update(maybe)
        if hard:
            found.hard.update(names, maybe)
    return found
