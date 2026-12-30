"""Reversible XOR masking of literals. The generated module contains its key."""

import ast
import secrets
from typing import Dict, List


def _decoder(key: int) -> str:
    # Interned like the literals of other modules: a dict finds them faster.
    return (
        "(lambda data, intern: tuple(intern("
        f"bytes(b ^ {key} for b in bytes.fromhex(s)).decode('utf8', 'surrogatepass'))"
        " for s in data))"
    )


def decoder_assignment(names: "Dict[str, str]") -> str:
    """One self-contained line that binds every literal to its variable.

    *names* maps the literals to the variables."""
    key = secrets.randbelow(255) + 1
    table = [
        bytes(b ^ key for b in value.encode("utf8", "surrogatepass")).hex()
        for value in names
    ]
    return f"{', '.join(names.values())}, = {_decoder(key)}({table!r}, __import__('sys').intern)"


def decoded_names(stmt: ast.stmt) -> "List[str]":
    """The variables if *stmt* is such a line, otherwise nothing."""
    if not (
        isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Tuple)
        and all(isinstance(t, ast.Name) for t in stmt.targets[0].elts)
        and isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Lambda)
    ):
        return []
    func = stmt.value.func
    key = next((
        n.right.value for n in ast.walk(func)
        if isinstance(n, ast.BinOp) and isinstance(n.right, ast.Constant)
    ), None)
    if ast.dump(func) != ast.dump(ast.parse(_decoder(key), mode="eval").body):
        return []
    return [t.id for t in stmt.targets[0].elts]
