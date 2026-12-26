"""Which index checks are done once on entry, and which stay where they are."""

from __future__ import annotations

import pytest

from .test_arrays import MATMUL, translate

UNCHECKED = "with _ptp_cython.boundscheck(False), _ptp_cython.wraparound(False):"


def dense(src: str) -> str:
    """The body for contiguous arrays."""
    if "_ptp_is_dense(a)" not in src[src.index("def f("):]:
        return ""
    lines = src[src.index("        if _ptp_is_dense("):].splitlines()
    end = next(i for i, x in enumerate(lines) if i and not x.startswith(" " * 9))
    return "\n".join(lines[:end])


def body(tmp_path, code):
    return dense(translate(tmp_path, "def f(a, b, n, k):\n    s = 0.0\n" + code + "    return s\n"))


def test_matmul(tmp_path):
    out = dense(translate(tmp_path, MATMUL.replace("matmul", "f")))
    for condition in ("a__d.shape[0]", "a__d.shape[1]", "b__d.shape[0]", "b__d.shape[1]"):
        assert f"n__a <= {condition}" in out
    # ``c`` has the size n, so there is nothing to check for it.
    assert "c__d.shape" not in out
    assert out.count("with ") == 1
    assert out.index("with ") < out.index("for i")
    src = translate(tmp_path, MATMUL)
    assert "cdef const double[:, ::1] a__d" in src and "cdef double[:, ::1] c__d" in src


@pytest.mark.parametrize("code, conditions", [
    ("    for i in range(len(a)):\n        s += a[i] * 2.0\n", []),
    ("    for i in range(1, len(a) - 1):\n        s += a[i - 1] * a[i + 1]\n", []),
    ("    for i in range(len(a)):\n        s += a[i] * b[i]\n",
     ["a__d.shape[0] <= b__d.shape[0]"]),
    ("    for i in range(len(a)):\n        s += b[i, 0] * b[i, 2] * a[i]\n",
     ["a__d.shape[0] <= b__d.shape[0]", "3 <= b__d.shape[1]"]),
    ("    for i in range(k, n):\n        s += a[i - k] * a[i]\n",
     ["n__a <= a__d.shape[0]", "0 <= k__a", "n__a <= a__d.shape[0] + k__a"]),
    ("    for i in range(n):\n        for j in range(k):\n            s += a[i * k + j] * 2.0\n",
     ["k__a * n__a <= a__d.shape[0]", "0 <= k__a"]),
    ("    m = len(a)\n    for i in range(m):\n        s += a[(i + 1) % m] * 2.0\n", []),
], ids=["len", "stencil", "two", "columns", "offset", "flat", "ring"])
def test_conditions(tmp_path, code, conditions):
    out = body(tmp_path, code)
    assert UNCHECKED in out
    for c in conditions:
        assert c in out, out
    if not conditions:
        assert " <= " not in out


def test_length_is_not_compared_with_a_limit(tmp_path):
    """Two int arrays: their size bounds the numbers, but not the index."""
    out = dense(translate(tmp_path, (
        "def f(a, b):\n    for i in range(len(a)):\n        if a[i] == 3 and b[i] > 2:\n"
        "            b[i] = i * 100000000\n        b[i] += abs(i - 20)\n        a[i] -= 1\n")))
    assert "a__d.shape[0] <= b__d.shape[0]" in out
    assert "2147483647" not in out


@pytest.mark.parametrize("code", [
    "    for i in range(len(a)):\n        s += a[i + 1] * 2.0\n",
    "    for i in range(len(a)):\n        s += a[i - 1] * 2.0\n",
    "    for i in range(len(a) + 1):\n        s += a[i] * 2.0\n",
    "    i = 0\n    while a[i] > 0:\n        i += 1\n        s += a[i] * 2.0\n",
    "    for i in b:\n        s += a[int(i)] * 2.0 + a[0]\n",
    "    for i in range(n):\n        if i < len(a):\n            s += a[i] * 2.0\n",
], ids=["next", "previous", "long", "while", "unknown", "guarded"])
def test_checks_stay(tmp_path, code):
    out = body(tmp_path, code)
    assert UNCHECKED not in out


def test_other_objects_keep_their_checks(tmp_path):
    out = body(tmp_path, (
        "    xs = [1.0, 2.0]\n"
        "    for i in range(len(a)):\n"
        "        s += a[i] * a[i]\n"
        "        print(xs[i])\n"
        "        s += a[i] * 3.0 + a[i]\n"
    ))
    for line in out.splitlines():
        if "xs[" in line:
            assert line.startswith(" " * 16) and not line.startswith(" " * 17), out
    assert out.count(UNCHECKED) == 2
