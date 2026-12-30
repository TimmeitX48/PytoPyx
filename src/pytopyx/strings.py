"""Functions that go through the characters of a string.

A character of a ``str`` is a string of length one in Python and a number in C
(``Py_UCS4``).  Comparing such numbers takes a fraction of the time, so a local
that only ever holds characters gets that C type (the kind ``char``), unless it
is mostly needed as an object.

Nothing is known about an argument.  A function that looks at the characters of
one gets another body, which runs if the argument is a plain ``str``.  Ints that
are used as an index there are typed as well, even if the function changes them
(``pos += 1``).

Only the uses listed in :func:`char_compare` and :data:`CHAR_METHODS` work with
the number.  Everything else gets a string again, see
:class:`pytopyx.boxing.Boxer`.
"""

from __future__ import annotations

import ast
from typing import Callable, Optional

from .prover import (
    CHAR_METHODS,
    FastBody,
    _FunctionProver,
    _Specializer,
    char_compare,
    is_char_literal,
)

__all__ = ["CHAR_METHODS", "StringSpecializer", "char_compare", "is_char_literal"]


class StringSpecializer(_Specializer):
    """Builds the body for arguments that are strings."""

    SUFFIX = "__s"

    def _possible(self) -> bool:
        return (
            super()._possible() and self.base._builtin("str")
            and any(isinstance(n, (ast.For, ast.While)) for n, _ in self.base.nodes)
            and any(self._about_chars(n) for n, _ in self.base.nodes)
        )

    @staticmethod
    def _about_chars(node: ast.AST) -> bool:
        if isinstance(node, ast.Compare):
            return any(
                isinstance(n, ast.Constant) and isinstance(n.value, str)
                for x in (node.left, *node.comparators) for n in ast.walk(x)
            )
        if isinstance(node, ast.Call):
            f = node.func
            return isinstance(f, ast.Attribute) and f.attr in CHAR_METHODS or (
                isinstance(f, ast.Name) and f.id == "ord"
            )
        return False

    def build(self) -> Optional[FastBody]:
        fast = super().build()
        if fast is not None and not any(t == "str" for _, t in fast.checks.values()):
            return None  # the ordinary specializer does the same
        return fast

    def _guess(self, param: ast.arg) -> Optional[str]:
        base, name = self.base, param.arg
        values = base.bindings.get(name, ())
        if any(v is None for v in values):
            return None
        if self._is_index(name, set()):
            return "long" if values else "index"
        for n in base._loads(name):
            p = base.parent.get(id(n))
            if isinstance(p, ast.Subscript) and p.value is n:
                return "str"
            if isinstance(p, ast.Call) and p.args == [n]:
                n, p = p, base.parent.get(id(p))  # enumerate(text)
            if isinstance(p, ast.For) and p.iter is n:
                return "str"
        return None

    def _pays_off(self, fast: FastBody, prover: _FunctionProver) -> bool:
        """Is a character compared or tested in a loop?"""
        in_c: Callable[[ast.AST], bool] = prover.char_in_c
        return any(
            prover._weight(n) >= 5 and prover.is_c_char(n) and in_c(n)
            for n, _ in prover.nodes
            if isinstance(n, (ast.Name, ast.Subscript)) and isinstance(n.ctx, ast.Load)
        )
