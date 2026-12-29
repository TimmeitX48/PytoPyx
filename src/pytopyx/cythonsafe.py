"""Rewrites for valid Python that Cython itself does not accept."""

from __future__ import annotations

import ast
from typing import Iterator, List, Optional, Set

from .prover import FuncNode

_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def drop_type_params(tree: ast.Module) -> List[str]:
    """Remove the ``[T]`` of generic functions that need it for annotations only.

    Cython keeps annotations as text, so nothing looks ``T`` up any more.
    Returns a description of every other use of the PEP 695 syntax: removing
    the parameters of a class would break ``A[int]`` and ``class A[T](Base[T])``.
    """
    problems = []
    for node in ast.walk(tree):
        params = getattr(node, "type_params", None)
        if type(node).__name__ == "TypeAlias":
            problems.append(
                f"line {node.lineno}: 'type {node.name.id} = ...' is not supported by "
                "Cython; write a plain assignment"
            )
        elif not params:
            continue
        elif isinstance(node, ast.ClassDef):
            problems.append(
                f"line {node.lineno}: type parameters of class '{node.name}' are not "
                "supported by Cython; use typing.TypeVar and typing.Generic"
            )
        elif {p.name for p in params} & set(_names_at_run_time(node)):
            problems.append(
                f"line {node.lineno}: function '{node.name}' uses its type parameters "
                "at run time, which Cython does not support; use typing.TypeVar"
            )
        else:
            node.type_params = []
    return problems


def _names_at_run_time(node: ast.AST) -> Iterator[str]:
    """Names used below *node* outside annotations and type parameters."""
    for field, value in ast.iter_fields(node):
        if field in ("annotation", "returns", "type_params"):
            continue
        for child in value if isinstance(value, list) else [value]:
            if isinstance(child, ast.Name):
                yield child.id
            elif isinstance(child, (ast.Global, ast.Nonlocal)):
                yield from child.names
            elif isinstance(child, ast.AST):
                yield from _names_at_run_time(child)


class DefaultNames(ast.NodeTransformer):
    """Rewrite ``def f(a=K, K=K)``.

    Cython takes the ``K`` in the default of ``a`` for the parameter declared
    later and refuses to compile.  The value is read under another name before
    the ``def``, or through a lambda where a new name could be noticed.
    """

    def __init__(self) -> None:
        self._count = 0
        # Names bound directly in the class body being visited; None elsewhere.
        self._class_names: Optional[Set[str]] = None

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        outer = self._class_names
        for field in ("decorator_list", "bases", "keywords"):
            setattr(node, field, [self.visit(n) for n in getattr(node, field)])
        self._class_names = set(_bound_here(node.body))
        node.body = self._body(node.body)
        self._class_names = outer
        return node

    def visit_Lambda(self, node: ast.Lambda) -> ast.AST:
        self._defaults(node.args, None)
        outer, self._class_names = self._class_names, None
        node.body = self.visit(node.body)
        self._class_names = outer
        return node

    def _function(self, node):
        before: List[ast.stmt] = []
        after: List[ast.stmt] = []
        self._defaults(node.args, (before, after))
        node.decorator_list = [self.visit(n) for n in node.decorator_list]
        outer, self._class_names = self._class_names, None
        node.body = self._body(node.body)
        self._class_names = outer
        return [*before, node, *after] if before else node

    visit_FunctionDef = visit_AsyncFunctionDef = _function

    def _body(self, stmts: List[ast.stmt]) -> List[ast.stmt]:
        out: List[ast.stmt] = []
        for s in stmts:
            new = self.visit(s)
            out.extend(new if isinstance(new, list) else [new])
        return out

    def _defaults(self, args: ast.arguments, around) -> None:
        params = [*args.posonlyargs, *args.args]
        owners = [
            *zip(params[len(params) - len(args.defaults):], args.defaults),
            *((a, d) for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None),
        ]
        order = [a.arg for a in [*params, *args.kwonlyargs, args.vararg, args.kwarg] if a]
        new = {}
        for param, default in owners:
            later = set(order[order.index(param.arg) + 1:])
            new[id(default)] = _Replace(later, self, around).visit(default)
        args.defaults = [new[id(d)] for d in args.defaults]
        args.kw_defaults = [d and new[id(d)] for d in args.kw_defaults]

    def read_early(self, node: ast.Name, around) -> ast.expr:
        in_class = self._class_names is not None
        own = in_class and node.id in self._class_names
        if around is None and own:
            return node  # a lambda cannot see the names of the class
        if around is None or (in_class and not own):
            call = ast.parse(f"(lambda: {node.id})()", mode="eval").body
            return ast.copy_location(call, node)
        before, after = around
        name = f"__ptp_default_{self._count}__"
        self._count += 1
        store = ast.Assign([ast.Name(name, ast.Store())], ast.Name(node.id, ast.Load()))
        before.append(ast.copy_location(store, node))
        after.append(ast.copy_location(ast.Delete([ast.Name(name, ast.Del())]), node))
        return ast.copy_location(ast.Name(name, ast.Load()), node)


class _Replace(ast.NodeTransformer):
    """Replace *names* in a default, except where they are read later or in a
    scope of their own."""

    def __init__(self, names: Set[str], owner: DefaultNames, around) -> None:
        self.names = names
        self.owner = owner
        self.around = around

    def visit_Name(self, node: ast.Name) -> ast.expr:
        if node.id in self.names and isinstance(node.ctx, ast.Load):
            return self.owner.read_early(node, self.around)
        return node

    def visit_Lambda(self, node: ast.Lambda) -> ast.expr:
        # The body runs later; the defaults are evaluated here and now.
        args = node.args
        args.defaults = [self.visit(d) for d in args.defaults]
        args.kw_defaults = [d and self.visit(d) for d in args.kw_defaults]
        return self.owner.visit(node)

    def _comprehension(self, node):
        node.generators[0].iter = self.visit(node.generators[0].iter)
        return node

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comprehension


def _bound_here(stmts: List[ast.stmt]) -> Iterator[str]:
    """Names bound by *stmts* themselves, not in nested scopes."""
    todo: List[ast.AST] = list(stmts)
    while todo:
        node = todo.pop()
        if isinstance(node, (*FuncNode, ast.ClassDef)):
            yield node.name
        elif isinstance(node, (ast.Lambda, *_COMPREHENSIONS)):
            continue
        else:
            if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
                yield node.id
            elif isinstance(node, ast.alias):
                yield (node.asname or node.name).split(".")[0]
            elif isinstance(node, ast.ExceptHandler) and node.name:
                yield node.name
            todo.extend(ast.iter_child_nodes(node))
