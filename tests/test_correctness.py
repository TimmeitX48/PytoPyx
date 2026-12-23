"""Regression tests for semantic-correctness fixes in the emitted source."""

from __future__ import annotations

import ast

import pytest

from pytopyx.translator import Translator


@pytest.fixture
def translate(tmp_path):
    def run(code: str) -> str:
        src = tmp_path / "m.py"
        src.write_text(code, encoding="utf-8")
        t = Translator()
        t.translate(src)
        return t.result_source.split("\n", 1)[1]

    return run


@pytest.mark.parametrize(
    "code",
    [
        "def f(a=42):\n    return a * 2\n",
        "def f(*, scale=3):\n    return scale * 2\n",
        "def total(*values):\n    n = 0\n    for v in values:\n        n += v\n    return n\n",
        "def f(**kw):\n    return 1\n",
        "def f(a, /, b, *, c=1):\n    return a + b + c\n",
        "async def load():\n    return 1\n",
        "def half(n):\n    return n / 2\n",
        "def f(n):\n    x = 9\n    return x ** 2, 2 ** n\n",
        "total: int = 0\n",
        "plain: bytes\n",
        "class A:\n    x: int = 1\n",
        "x = 1 // 0\n",
        "x = 1 / 0\n",
        "x = 0\nx = x + 1\n",
        "x = 1\nx = f()\n",  # f may read the global x
    ],
)
def test_unchanged(translate, code):
    out = translate(code).split("\nif __name__ is None:")[0]
    assert ast.dump(ast.parse(out)) == ast.dump(ast.parse(code))


@pytest.mark.parametrize(
    "expr, folded",
    [
        ("4 / 2", "2.0"),
        ("4 // 2", "2"),
        ("2 ** 3", "8"),
        ("4 ** 0.5", "2.0"),
        ("10 ** 15", "1000000000000000"),
        ("-3_000_000_000", "-3000000000"),
        ("10 ** -2", "0.01"),
        ("-(2 + 3)", "-5"),
        ("(-1) ** n", "(-1) ** n"),
        ("(-2 - 3) ** n", "(-5) ** n"),
        ("(2 - 7).bit_length()", "(-5).bit_length()"),
        ("1e308 * 10", "1e+308 * 10"),
        ("9 ** 9 ** 9", "9 ** <object>(387420489)"),
        ("'ab' * 10 ** 9", "'ab' * 1000000000"),
        ("1 is 1", "1 is 1"),
    ],
)
def test_folding(translate, expr, folded):
    assert translate(f"x = {expr}\n").splitlines()[0] == f"x = {folded}"


def test_nested_function_does_not_affect_outer(translate):
    out = translate(
        "def outer(x: float):\n    def inner():\n        return 's'\n"
        "    inner()\n    return x + 1\n"
    )
    assert "def outer(double x):" in out  # nested functions rule out cpdef
