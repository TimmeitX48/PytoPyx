"""Unit tests for the AST-level optimization passes."""

from __future__ import annotations

import sys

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


class TestConstantFolding:
    @pytest.mark.parametrize(
        "code, expected",
        [
            ("i = 2 * 2", "i = 4"),
            ("n = -(2 + 3)", "n = -5"),
            ('label = "a" + "b"', "label = 'ab'"),
            ("x = 1 // 0", "x = 1 // 0"),
            ("b = 2 < 1", "b = False"),
        ],
    )
    def test_folded(self, translate, code, expected):
        assert translate(code + "\n").strip() == expected

    def test_folded_float_is_typed(self, translate):
        assert "cdef double x" in translate("def f():\n    x = 3 / 2\n    return x\n")

    @pytest.mark.skipif(sys.version_info < (3, 10), reason="match")
    def test_patterns_are_not_expressions(self, translate):
        code = "match x:\n    case 1 + 2j:\n        pass\n    case -1:\n        pass"
        assert "== 1 + 2j" in translate(code)

    def test_sum_of_strings_is_no_docstring(self, translate):
        code = 'def f():\n    "a" + "b"\n    return "c" + "d"\n'
        assert translate('"a" + "b"\n' + code) == (
            "'a' + 'b'\n\ndef f():\n    'a' + 'b'\n    return 'cd'\n")


class TestDeadStoreElimination:
    def test_overwritten_literal_removed(self, translate):
        assert translate("x = 0\nx = 3.5\n") == "x = 3.5\n"

    @pytest.mark.parametrize(
        "code",
        ["s = 0\ns = s + 1\n", "a = 1\nb = 2\na = 3\n", "x = 1\nx += 1\n",
         "class E(Enum):\n    A = 1\n    A = 2\n"],
    )
    def test_kept(self, translate, code):
        assert translate(code).split("\nif __name__")[0].split() == code.split()


class TestAccumulator:
    CODE = (
        "import numpy as np\ndef acc():\n    data = np.zeros(3)\n    total = {}\n"
        "    for i in range(len(data)):\n        total {}\n    return total\n"
    )

    @pytest.mark.parametrize(
        "step", ["+= data[i]", "-= data[i]", "*= data[i]", "= total + data[i] * 2.0"]
    )
    def test_float_start_is_double(self, translate, step):
        assert "cdef double total" in translate(self.CODE.format("0.0", step))

    def test_int_start_stays_python(self, translate):
        # With an empty array the result is the int 0, not 0.0.
        assert "double total" not in translate(self.CODE.format("0", "+= data[i]"))


class TestDirectIteration:
    CODE = (
        "import numpy as np\ndef f():\n    data = np.zeros(5)\n    s = 0.0\n"
        "    for i in range({}):\n        {}\n    return s\n"
    )

    @pytest.mark.parametrize("bound", ["len(data)", "data.shape[0]"])
    def test_rewritten(self, translate, bound):
        out = translate(self.CODE.format(bound, "s += data[i]"))
        assert "for _pv1 in data:" in out
        assert "cdef double _pv1" in out
        assert "range(" not in out.split("def f")[1].split("for ")[1]

    @pytest.mark.parametrize(
        "body",
        ["data[i] = i", "pass", "s += data[i + 1]", "s += data[i] * i",
         "data[0] = data[i]", "i = 3"],
    )
    def test_not_rewritten(self, translate, body):
        assert "range(len(data))" in translate(self.CODE.format("len(data)", body))

    def test_index_used_elsewhere(self, translate):
        code = self.CODE.format("len(data)", "s += data[i]").replace("return s", "return s, i")
        assert "range(len(data))" in translate(code)


class TestNumpyDtypes:
    CODE = "import numpy as np\ndef f():\n    x = {}\n    return x[0]\n"

    @pytest.mark.parametrize(
        "expr",
        ["np.zeros(3)", "np.zeros(3, np.float64)", "np.zeros(3, dtype=float)",
         "np.arange(0.0, 5)", "np.array([1.0, 2.0])", "np.full(3, 1.5)",
         "np.linspace(0, 1, 5)"],
    )
    def test_float64(self, translate, expr):
        assert "cdef double[:] x" in translate(self.CODE.format(expr))

    @pytest.mark.parametrize(
        "expr",
        ["np.arange(5)", "np.array([1, 2, 3])", "np.zeros(3, np.int64)",
         "np.zeros(3, dtype=int)", "np.zeros(3, np.int32)", "np.full(3, 1)",
         "np.zeros(3, dtype=np.float32)", "np.arange(5, dtype='int64')"],
    )
    def test_other(self, translate, expr):
        assert "cdef" not in translate(self.CODE.format(expr))
