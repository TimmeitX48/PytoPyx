"""The quick replacements for ``ast.iter_child_nodes`` and ``deepcopy``."""

import ast
import copy
from pathlib import Path

import pytest

import pytopyx
from pytopyx import prover
from pytopyx.prover import ProvenTypes, child_nodes, copy_tree, own_nodes

FILES = sorted(Path(pytopyx.__file__).parent.glob("*.py"))


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_same_as_the_standard_library(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        assert child_nodes(node) == list(ast.iter_child_nodes(node))
    twin = copy_tree(tree)
    assert ast.dump(twin, include_attributes=True) == ast.dump(tree, include_attributes=True)
    mine = {id(n) for n in ast.walk(tree) if n._fields}
    assert not any(id(n) in mine for n in ast.walk(twin))


def test_copy_is_independent():
    tree = ast.parse("def f(a, b=1):\n    a.x = [b, a + 2]\n    return a\n")
    tree.body[0]._mark = 7
    before = ast.dump(tree)
    twin = copy_tree(tree)
    assert twin.body[0]._mark == 7
    twin.body[0].body[0].value.elts.pop()
    twin.body[0].body.append(ast.Pass())
    for n in ast.walk(twin):
        if isinstance(n, ast.Name):
            n.id = "changed"
    assert ast.dump(tree) == before
    assert ast.dump(copy.deepcopy(tree)) == before


def test_function_is_scanned_once(monkeypatch):
    """The analysis of the unchanged function shares one list of nodes."""
    seen = []

    def counted(stmts, captured):
        seen.append(id(stmts))
        return own_nodes(stmts, captured)

    tree = ast.parse("def f(a):\n    b = a\n    return b\n")
    body = id(tree.body[0].body)
    monkeypatch.setattr(prover, "own_nodes", counted)
    types = ProvenTypes().infer(tree)
    assert seen.count(body) == 1
    assert not types.scans  # later passes change the tree
