"""Which functions get a body for numpy arrays, and what it looks like."""

from __future__ import annotations

import pytest

from pytopyx.translator import Translator

MATMUL = '''"""Doc."""
from __future__ import annotations
import numpy as np

def matmul(a, b, n):
    c = np.zeros((n, n), dtype=np.float64)
    for i in range(n):
        for j in range(n):
            s = 0.0
            for k in range(n):
                s += a[i, k] * b[k, j]
            c[i, j] = s
    return c
'''


def translate(tmp_path, code, **options):
    path = tmp_path / "mod.py"
    path.write_text(code, encoding="utf-8")
    translator = Translator(cross_module=False, **options)
    translator.translate(path)
    return translator.result_source


@pytest.mark.parametrize("trust", [True, False])
def test_matmul_is_typed(tmp_path, trust):
    src = translate(tmp_path, MATMUL, trust_annotations=trust)
    assert "cdef const double[:, :] a__a" in src
    assert "cdef const double[:, :] b__a" in src
    assert "cdef double[:, :] c__a" in src
    assert "cdef double s__a" in src
    assert "s__a += a__a[i__a, k__a] * b__a[k__a, j__a]" in src
    assert "return c\n" in src  # the array, not the view
    assert src.index("from __future__") < src.index("cdef extern from") < src.index("def matmul")


def test_dimensions_and_element_type_follow_the_use(tmp_path):
    src = translate(tmp_path, (
        "def f(a, g, t):\n"
        "    s = 0.0\n"
        "    for i in range(len(a)):\n"
        "        if g[i, 0] == 1:\n"
        "            s += a[i] * t[i, 0, 1]\n"
        "    return s\n"
    ))
    assert "_ptp_is_array(a, 'f', 1, -1, False)" in src
    assert "_ptp_is_array(g, 'i', 2, -1, False)" in src
    assert "_ptp_is_array(t, 'f', 3, -1, False)" in src


def test_unpacked_row_checks_the_row_length(tmp_path):
    src = translate(tmp_path, (
        "def f(p):\n"
        "    for i in range(len(p)):\n"
        "        x, y, z = p[i]\n"
        "        p[i, 0] = x * y + z\n"
        "    return p\n"
    ))
    assert "_ptp_is_array(p, 'f', 2, 3, True)" in src


@pytest.mark.parametrize("body", [
    "    return a[0] * 2.0\n",  # no loop
    "    for i in range(3):\n        print(a[i])\n",  # only objects
    "    for i in range(3):\n        a[i, 0] = a[i] * 2.0\n",  # rows
    "    for k in a:\n        a[k] = a[k] * 2.0\n",  # the index may be anything
    "    for i in range(3):\n        a['x'] = a[i] * 2.0\n",  # a dict
    "    a = a[1:]\n    for i in range(3):\n        a[i] = a[i] * 2.0\n",
    "    f = lambda: a\n    for i in range(3):\n        a[i] = a[i] * 2.0\n",
], ids=["loop", "print", "rows", "keys", "dict", "rebound", "closure"])
def test_left_alone(tmp_path, body):
    src = translate(tmp_path, "def f(a):\n" + body)
    assert "_ptp_is_array" not in src
    assert "[:" not in src.replace("a[1:]", "")


def test_modules_without_arrays_get_no_helpers(tmp_path):
    assert "_ptp_" not in translate(tmp_path, "def f(x: float):\n    return x * 2.0\n")


def test_flat_index_is_calculated_in_c(tmp_path):
    src = translate(tmp_path, (
        "def f(a, w, h):\n"
        "    s = 0.0\n"
        "    for y in range(h):\n"
        "        for x in range(w):\n"
        "            k = y * w + x\n"
        "            s += a[k] * a[y * w + x]\n"
        "    return s\n"
    ))
    assert "cdef Py_ssize_t k" in src
    assert "_ptp_is_small(a)" in src
    assert "(type(w) is int) and (-2147483647 <= w <= 2147483647)" in src
    assert "<object>" not in src[src.index("def f("):src.index("    s = 0.0\n    for")]


def test_float32_and_int32_have_bodies_of_their_own(tmp_path):
    src = translate(tmp_path, (
        "def f(a, g):\n"
        "    s = 0.0\n"
        "    for i in range(len(a)):\n"
        "        if g[i] == 1:\n"
        "            s += a[i] * 0.1\n"
        "    return s\n"
    ))
    for size_a, size_g in (("", ""), (", 4", ", 4"), (", 4", ""), ("", ", 4")):
        assert (
            f"if _ptp_is_array(a, 'f', 1, -1, False{size_a})"
            f" and _ptp_is_array(g, 'i', 1, -1, False{size_g})"
        ) in src
    assert src.count("and _ptp_is_weak():") == 3
    assert "<float>(s__a32) + a__a32[i] * <float>(0.1)" in src


def test_no_int32_body_without_int_arrays(tmp_path):
    src = translate(tmp_path, MATMUL)
    assert src.count("if _ptp_is_array(") == 2
    assert "const float[:, ::1]" in src
    assert " int[:" not in src
