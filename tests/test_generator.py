"""Unit tests for the source text produced by the PyxGenerator pass."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from pytopyx.generator import DIRECTIVES
from pytopyx.translator import Translator


@pytest.fixture
def gen(tmp_path):
    def run(code: str, **options) -> str:
        src = tmp_path / "mod.py"
        src.write_text(code, encoding="utf-8")
        t = Translator(**options)
        t.translate(src)
        run.translator = t
        return t.result_source

    return run


def body(source: str) -> str:
    """The generated module without its directive line."""
    first, rest = source.split("\n", 1)
    assert first == DIRECTIVES
    return rest


class TestVerbatim:
    """Everything that gets no C type is reproduced completely."""

    @pytest.mark.parametrize(
        "code",
        [
            "class A(B, metaclass=M, flag=1):\n    pass",
            "while False:\n    x = 1\nelse:\n    x = 2",
            pytest.param(
                "try:\n    f()\nexcept* ValueError as e:\n    g(e)",
                marks=pytest.mark.skipif(sys.version_info < (3, 11), reason="except*"),
            ),
            "async def f():\n    async for x in y:\n        pass\n    else:\n        z()",
            "def f(flag):\n    if flag:\n        global state\n        state = 1",
            "if 0:\n    import a\nelse:\n    import b",
            "def f():\n    if False:\n        yield",
            "@dec(1)\nclass A:\n    x: int = 1",
            pytest.param(
                "match x:\n    case {'k': v, **rest} if v:\n        pass\n    case -1 | [_, *_]:\n        pass",
                marks=pytest.mark.skipif(sys.version_info < (3, 10), reason="match"),
            ),
            "def f(a: 'T', /, b: int=1, *c: str, d: bool=True, **e: dict) -> None:\n    pass",
            "with a as b, c:\n    pass",
            "x = (-1) ** n",
            "for a, (b, *c) in d:\n    continue",
        ],
    )
    def test_reproduced(self, gen, code):
        out = ast.parse(body(gen(code)))
        # Trailing ``if __name__ is None`` only declares names to Cython.
        if ast.unparse(out.body[-1]).startswith("if __name__ is None"):
            out.body.pop()
        assert ast.unparse(out) == ast.unparse(ast.parse(code))

    def test_module_variables_stay_python(self, gen):
        # Other modules may read and write them at any time.
        assert "cdef" not in gen("speed = 1.5\nname = 'a'\nfor i in range(3):\n    pass")

    def test_bom_is_accepted(self, tmp_path):
        src = tmp_path / "bom.py"
        src.write_bytes(b"\xef\xbb\xbfx = 1\n")
        t = Translator()
        t.translate(src)
        assert "x = 1" in t.result_source


class TestDeclarations:
    def test_declared_at_function_top_after_docstring(self, gen):
        out = gen('def f():\n    """doc"""\n    x = 1.5\n    return x')
        lines = [s.strip() for s in out.splitlines()]
        at = lines.index('"""doc"""')
        assert lines[at + 1].startswith("cdef double x  # inferred: double")
        assert lines[at + 2] == "x = 1.5"

    def test_cpdef_from_float_annotations(self, gen):
        out = gen("def add(a: float, b: float = 1) -> float:\n    return a + b")
        assert "cpdef double add(double a, double b=1):" in out

    def test_cpdef_without_float_result(self, gen):
        # Falling off the end returns None, which a double cannot hold.
        out = gen("def f(a: float):\n    if a > 0:\n        return a")
        assert "cpdef f(double a):" in out

    def test_exact_mode_ignores_annotations(self, gen):
        out = gen("def add(a: float) -> float:\n    return a", trust_annotations=False)
        assert "def add(a: float) -> float:" in out
        assert "cdef" not in out and "cpdef" not in out

    def test_parameter_named_like_c_type(self, gen):
        out = gen("def f(char, long: int = 1):\n    return lambda object: object")
        assert "def f(object char, object long=1):" in out
        assert "lambda object object: object" in out

    @pytest.mark.parametrize(
        "head",
        ["@dec\ndef f(a: float):", "def f(a: float, *b):", "async def f(a: float):"],
    )
    def test_not_cpdef(self, gen, head):
        assert "cpdef" not in gen(f"def dec(f):\n    return f\n{head}\n    return a")

    def test_output_is_reproducible(self, gen):
        code = "def f():\n" + "".join(f"    v{i} = {i}.5\n" for i in range(20))
        assert gen(code) == gen(code)
        names = [s.split()[2] for s in gen(code).splitlines() if "cdef" in s]
        assert names == [f"v{i}" for i in range(20)]


class TestBoxing:
    @pytest.mark.parametrize(
        "expr, expected",
        [
            ("max(0, x)", "max(<object>(0), <object>(x))"),
            ("x // 2", "<object>(x) // 2"),
            ("x % 2", "<object>(x) % 2"),
            ("1 if a else 0.5", "<object>(1) if a else <object>(0.5)"),
            ("x ** 0.5", "x ** <object>(0.5)"),
            ("hash(a) * 31", "<object>(hash(a)) * 31"),
            ("10 ** len(a)", "10 ** <object>(len(a))"),
            ("(1, 2.0) if a else (2.0, 1)", "<object>((1, 2.0)) if a else <object>((2.0, 1))"),
        ],
    )
    def test_boxed(self, gen, expr, expected):
        assert f"return {expected}" in gen(f"def f(a):\n    x = 1.5\n    return {expr}")

    @pytest.mark.parametrize("expr", ["x + 1", "x * x / 3", "max(a, a)"])
    def test_left_alone(self, gen, expr):
        assert "<object>" not in gen(f"def f(a):\n    x = 1.5\n    return {expr}")

    def test_loop_counter(self, gen):
        code = "def f(n):\n    s = 0\n    for i in range(n):\n        s += {}\n    return s"
        assert "s += n[i * 2 + 1]" in gen(code.format("n[i * 2 + 1]"))
        assert "<object>(i) * i" in gen(code.format("(i * i, n[i], n[i], n[i])"))
        # Only used as an object, so it stays one.
        assert "cdef" not in gen(code.format("i * i"))


class TestCheckedArguments:
    LOOP = "def f(x, n):\n    y = 0.0\n    for i in range(n):\n        y = y * x + i / n\n    return y"

    def test_second_body(self, gen):
        out = gen(self.LOOP)
        assert "cdef double x__c" in out and "cdef Py_ssize_t n__c" in out
        assert "y__c = y__c * x__c + i__c / n__c" in out
        assert "y = y * x + i / n" in out  # for any other argument

    @pytest.mark.parametrize(
        "code",
        [
            "def f(a, b):\n    return a + b",
            LOOP.replace("return y", "return locals()"),
            LOOP.replace("return y", "return lambda: y"),
            LOOP.replace("return y", "yield y"),
            LOOP.replace("def f", "type = 1\ndef f"),
        ],
    )
    def test_not_worth_it_or_not_possible(self, gen, code):
        assert "__c" not in gen(code)


class TestRuntimeNames:
    def test_injected_name_is_declared(self, gen):
        out = gen("globals()['A'] = 1\ndef f():\n    return A")
        assert "if __name__ is None:\n    A = None" in out

    def test_site_builtin_is_declared(self, gen):
        assert "    exit = None" in gen("def f():\n    exit(1)")

    def test_ordinary_names_are_not(self, gen):
        assert "__name__" not in gen("import a\ndef f(b):\n    return [a, b, len, c := 1]")

    def test_reserved_word_warns(self, gen):
        gen("def f(include):\n    return include")
        assert any("'include' is a reserved word" in w for w in gen.translator.warnings)


class TestNumpy:
    CODE = "import numpy as np\ndef f(n):\n    a = np.zeros({})\n    {}\n"

    def test_indexed_array_is_typed(self, gen):
        out = gen(self.CODE.format("n", "for i in range(n):\n        a[i] = 1.0"))
        assert "cdef double[:] a" in out

    @pytest.mark.parametrize(
        "shape, use",
        [
            ("n", "return a"),  # the caller expects an ndarray
            ("5", "return a.sum()"),
            ("5", "return a * 2"),
            ("5", "return a[n]"),  # n may be a slice, a mask, ...
            ("n", "return a[0]"),  # n may be a tuple
            ("5, dtype=np.float32", "return a[0]"),
        ],
    )
    def test_otherwise_stays_ndarray(self, gen, shape, use):
        assert "cdef" not in gen(self.CODE.format(shape, use))


def test_backend_accepts_plain_tree():
    from pytopyx.backends import CythonBackend
    from pytopyx.inferencer import TypeInferencer

    out = CythonBackend(TypeInferencer()).generate(ast.parse("x = 1"), [])
    assert body(out) == "x = 1\n"


def test_reported_annotations(tmp_path):
    src = tmp_path / "m.py"
    src.write_text("def f(a: float):\n    for i in range(3):\n        a += i\n    return a\n")
    found = {(a.scope, a.name, a.cython_type, a.kind) for a in Translator().translate(Path(src))}
    assert found == {
        ("f", "a", "double", "arg"),
        ("f", "i", "Py_ssize_t", "loop_var"),
        ("f", "f", "double", "cpdef"),
    }
