"""Which names may get a C type, and above all which may not."""

from __future__ import annotations

import ast
import textwrap

import pytest

from pytopyx.prover import ProvenTypes


def types(body: str, *, trust=False, args="", prelude="import math") -> dict:
    code = f"{prelude}\ndef f({args}):\n" + textwrap.indent(textwrap.dedent(body), "    ")
    p = ProvenTypes(trust_annotations=trust).infer(ast.parse(code))
    return {n: t.cython_type for n, t in p.scopes["f"].items()}


@pytest.mark.parametrize(
    "body",
    [
        "x = 1.5",
        "x = 3 / 2",
        "x = -2.5 * 4",
        "x = math.sqrt(4)",
        "x = float(y)",
        "x = 0.0\nfor q in y:\n    x += 1",
        "x = 1.0\nx = x * 2",
        "if y:\n    x = 1.0\nelse:\n    x = 2.0\nreturn x",
        "x = math.pi",
        "x = abs(-1.5)",
        "x, z = 1.5, 2.5",
        "for q in y:\n    x = 0.5\n    print(x)",
    ],
)
def test_float(body):
    assert types(body)["x"] == "double"


@pytest.mark.parametrize(
    "body",
    [
        "x = 1",  # Python ints do not overflow
        "x = 0\nx += 1.5",  # 0 if the loop body never ran
        "x = 1.5\nx = 1",
        "x = 1.5\nx += y",
        "x = y * 1.5",  # y may be a vector
        "x = 1.5\nx = None",
        "x = max(0, 1.5)",
        "x = 1.5\ndel x",
        "x = 1.5\nreturn lambda: x",
        "x = 1.5\nreturn [x for _ in y]",
        "x = 1.5\nreturn x is y",
        "x = 1.5\nreturn locals()",
        "if y:\n    x = 1.5\nreturn x",  # may be unbound
        "try:\n    x = float(y)\nexcept ValueError:\n    pass\nreturn x",
        "x, z = y",
        "x, *z = 1.5, 2.5",
        "global x\nx = 1.5",
        "with y as x:\n    x = 1.5",
        "x = 1.5\nfor x in y:\n    pass",
        "x = 2.0 ** y",
        "x = y > 1",
        "x = str(y)",  # may be a subclass of str
        "x = float(y)\nfloat = int",
        "double = 1.5\nchar = 1.5",
    ],
)
def test_not_typed(body):
    assert "x" not in types(body)
    assert not {"char", "double"} & set(types(body))


def test_shadowed_builtin_or_module():
    assert types("x = float(y)", prelude="def float(v): return v") == {}
    assert types("x = math.sqrt(4)", prelude="math = object()") == {}
    assert types("x = float(y)", prelude="from m import *") == {}
    assert types("x = []", args="list") == {}


def test_containers():
    assert types("a = []\nb = {}\nc = {1}\nd = f'{y}'\ne = 'x' + d") == {
        "a": "list", "b": "dict", "c": "set", "d": "str", "e": "str",
    }
    assert types("a = []\na += y") == {}  # y.__radd__ may return anything


class TestLoopCounter:
    def test_typed(self):
        assert types("for i in range(9):\n    z[i] = 0") == {"i": "Py_ssize_t"}

    def test_assigned_to_an_unused_name(self):
        assert types("for i in range(9):\n    last = i") == {
            "i": "Py_ssize_t", "last": "Py_ssize_t"}

    @pytest.mark.parametrize(
        "body",
        [
            "for i in range(9):\n    pass\nreturn i",
            "i = None\nfor i in range(9):\n    pass",
            "for i in range(9):\n    i += 1",
            "for i in range(10 ** 30):\n    break".replace("10 ** 30", str(10**30)),
            "for i in range(y, 9):\n    pass",
            "for i in y:\n    pass",
            "for i in range(9):\n    print(i)",
            "for i in range(9):\n    while y * i < y + i:\n        z[i] = 0",
        ],
    )
    def test_not_typed(self, body):
        assert "i" not in types(body)


class TestTrustedAnnotations:
    def test_float_argument(self):
        assert types("pass", trust=True, args="a: float, b: int, c") == {"a": "double"}

    def test_untrusted(self):
        assert types("pass", trust=False, args="a: float") == {}

    @pytest.mark.parametrize(
        "args, body",
        [("a: float = None", "pass"), ("a: float", "a = None"), ("a: float", "return a is None")],
    )
    def test_annotation_contradicted_by_code(self, args, body):
        assert types(body, trust=True, args=args) == {}


def test_same_method_name_in_two_classes():
    code = (
        "class A:\n    def f(self):\n        v = 1.5\n"
        "class B:\n    def f(self):\n        v = 'text'\n"
    )
    p = ProvenTypes().infer(ast.parse(code))
    assert p.type_of("A.f", "v").cython_type == "double"
    assert p.type_of("B.f", "v").cython_type == "str"


class TestCdefClass:
    GOOD = "class P:\n    def __init__(self):\n        self.x: float = 0\n"

    def check(self, code, **kw):
        return ProvenTypes(**kw).infer(ast.parse(code)).classes["P"]

    def test_eligible(self):
        assert self.check(self.GOOD).attrs == {"x": "double"}

    @pytest.mark.parametrize(
        "code, why",
        [
            (GOOD.replace("P:", "P(Base):"), "base classes"),
            ("@dec\n" + GOOD, "decorators"),
            (GOOD + "    label = 1\n", "non-method"),
            (GOOD + "    def __eq__(self, o):\n        return True\n", "__eq__"),
            (GOOD + "P.count = 0\n", "modified"),
            (GOOD + "class Q(P):\n    pass\n", "subclassed"),
            (GOOD + "    def off(self):\n        self.x = None\n", "other values"),
            (GOOD.replace(": float", ""), "no attribute annotated"),
        ],
    )
    def test_ineligible(self, code, why):
        info = self.check(code)
        assert not info.eligible and why in info.reason

    def test_never_in_exact_mode(self):
        assert not self.check(self.GOOD, trust_annotations=False).eligible


class TestInt:
    """Local ints are typed if they provably fit into 64 bits."""

    @pytest.mark.parametrize("body", [
        "x = 0\nfor q in y:\n    x += 1\nreturn x",
        "x = 0\nwhile x < 100:\n    x = 1 + x",
        "x = 10\nwhile x > 0:\n    x -= 2",
        "x = len(y)\nreturn y[x - 1]",
        "x = len(y) - 1\nz = x // 2\nreturn y[z]",
        "x = 1\nfor q in y:\n    x = (x * 1103515245 + 12345) % 2147483648\nreturn x",
        "x = 0\nfor q in range(9):\n    x = max(x, len(y) - q)\nreturn x",
        "x = 0\nfor q in range(9):\n    x = q if q % 2 else -1\nreturn y[x]",
        "x = 100\nfor q in y:\n    x += -1 if q else 1\nreturn x",
    ])
    def test_typed(self, body):
        assert types(body)["x"] == "Py_ssize_t"

    @pytest.mark.parametrize("body", [
        "x = 1\nfor q in y:\n    x *= 2",  # grows without a limit
        "x = 1\nfor q in y:\n    x += x",
        "x = 0\nz = 1\nfor q in y:\n    x += z\n    z += x",
        "x = 0\nz = 0\nfor q in y:\n    x = z + 1\n    z = x",
        "x = 0\nfor i in range(len(y)):\n    x += i * i",
        "x = 0\nfor q in y:\n    x += q",  # q may be anything
        "x = int(y)\nwhile x > 1:\n    x -= 1",
        "x = 0\nfor q in y:\n    x += 2 ** 62",
        "x = 0\nfor q in y:\n    x = True\nwhile x < 5:\n    pass",
        "x = 1\nprint(x)",  # needed as an object only
        "for q in y:\n    x = 1\nwhile x < 5:\n    pass",  # may be unbound
        "x = 1\nwhile x < 5:\n    x += 1\nreturn x is y",
        "x = 1\nwhile x < 5:\n    x += 1\nreturn lambda: x",
    ])
    def test_stays_an_object(self, body):
        assert "x" not in types(body)

    def test_range_from_a_local_int(self):
        assert types(
            "n = len(y)\nfor i in range(n):\n    k = i + 1\n"
            "    for j in range(k, n):\n        y[j] = 0"
        ) == dict.fromkeys(["n", "i", "k", "j"], "Py_ssize_t")
