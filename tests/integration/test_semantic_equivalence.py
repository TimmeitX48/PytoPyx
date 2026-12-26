"""Semantic-conformance integration tests.

These go one step further than ``test_cython_compile``: they not only check
that the generated ``.pyx`` *compiles*, they actually build a native ``.pyd``,
call the translated functions with hostile inputs (negative operands, zeroes,
string/list shapes) and assert the results are *value-equal* to what CPython
returns for the same source.

This is the guardrail for the integer/semantic-safety rules in the
inferencer: Cython has Python-compatible semantics for ``%``/``//``/``**``/
``/`` on ``cdef`` scalars (verified empirically), but ``**`` on ``cdef int``
goes through ``pow()`` and silently truncates negative exponents; the
inferencer therefore refuses to type unsound ``**`` and the tests pin that
down.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("cython")
pytest.importorskip("numpy")

from pytopyx.compilers import build_pyd, find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if find_compiler() is None:
    pytest.skip("no C compiler", allow_module_level=True)

# ----------------------------------------------------------------------
# One source module covering every construct under conformance test.
# ----------------------------------------------------------------------

SOURCE = """\
import numpy as np

def mod(a, b):
    return a % b


def floordiv(a, b):
    return a // b


def truediv(a, b):
    return a / b


def mul(a, b):
    return a * b


def power(a, b):
    return a ** b


def square(x):
    return x ** 2


def shout(a):
    return a + "!"


def scale(value, factor=2):
    return value * factor


def pos(a, /, b=1):
    return a + b


def kw(*, scale=3):
    return scale * 2


def runsum(n):
    total = 0
    for i in range(n):
        total += i
    return total


def elif_chain(x):
    if x > 0:
        return 1
    elif x < 0:
        return -1
    else:
        return 0


def sum_abs_cmp(a):
    # new builtin typings: sum()/abs() on typed values, bool comparison result
    data = np.zeros(4)
    data[1] = 2.5
    data[3] = 0.5
    s = sum(data[:2])
    m = min(data[:2])
    x = abs(a)
    b = a > 0
    return s, m, x, b


def neg_pow():
    x = 2
    y = -2
    return x ** y


def acc_from_array():
    data = np.array([1.0, 2.0, 3.0])
    total = 0
    for i in range(len(data)):
        total += data[i]
    return total


def reassign_acc():
    # ``total = total + a[i]`` (not ``+=``) is where the accumulator would be
    # silently typed ``int`` — Cython then refuses ``double -> int`` at compile.
    data = np.array([1.5, 2.5, 3.0])
    total = 0
    for i in range(len(data)):
        total = total + data[i]
    return total


def escaped_float_lit():
    # the non-typed path must survive and stay Python-exact
    x = 0
    x = x + 0.5
    y = 2
    y = y + 3.25
    return x, y


def int32_typed_sum():
    # int32 must map to ``int[:]`` so values stay exact (int64 would miscompile
    # as ``long`` on 32-bit-long platforms and lose the buffer contract).
    data = np.zeros(4, np.int32)
    data[1] = 7
    data[2] = -3
    total = 0
    for i in range(len(data)):
        total += int(data[i])
    return total


def arange_float_typed():
    data = np.arange(0.0, 3.0)
    total = 0.0
    for i in range(len(data)):
        total += data[i]
    return total


def arange_int_untyped():
    # default ``int64`` stays un-annotated; values must be Python-exact
    data = np.arange(5)
    return data[0], data[4]


def array_ints_untyped():
    data = np.array([1, 2, 3])
    total = 0
    for i in range(len(data)):
        total += data[i]
    return total


def row_direct():
    mat = np.zeros((3, 4))
    total = 0
    for i in range(mat.shape[0]):
        row = mat[i]
        total += row[0]
    return total


def condensed_sum():
    data = np.zeros(6)
    total = 0
    for i in range(len(data)):
        total += data[i] * 2.0
    return total
"""


@pytest.fixture(scope="module")
def compiled_module(tmp_path_factory):
    """Build the semantic source once, return the loadable .pyd module."""
    out = tmp_path_factory.mktemp("semantic_pyd")
    src = out / "semantic_source.py"
    src.write_text(SOURCE, encoding="utf-8")
    pyd = build_pyd(src, out)
    spec = importlib.util.spec_from_file_location("semantic_source", pyd)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def assert_value(fn_name, *args, ref, compiled):
    got = getattr(compiled, fn_name)(*args)
    assert got == ref, (
        f"{fn_name}{args!r}: cython={got!r} python={ref!r}"
    )


class TestNumericSemantics:
    def test_mod_signs(self, compiled_module):
        for a, b in [(-7, 3), (7, -3), (-7, -3), (7, 3), (6, -2), (-6, 2)]:
            assert_value("mod", a, b, ref=a % b, compiled=compiled_module)

    def test_floor_division_signs(self, compiled_module):
        for a, b in [(-7, 3), (7, -3), (-7, -3), (7, 3)]:
            assert_value("floordiv", a, b, ref=a // b, compiled=compiled_module)

    def test_true_division_signs(self, compiled_module):
        for a, b in [(-7, 3), (7, -3), (-7, -3), (9, 2)]:
            assert_value("truediv", a, b, ref=a / b, compiled=compiled_module)

    def test_multiplication(self, compiled_module):
        assert_value("mul", -7, 3, ref=-21, compiled=compiled_module)

    def test_power_negative_exponent(self, compiled_module):
        assert_value("power", 2, -2, ref=2 ** -2, compiled=compiled_module)

    def test_power_zero_exponent(self, compiled_module):
        assert_value("power", -7, 0, ref=(-7) ** 0, compiled=compiled_module)

    def test_square_negative_base(self, compiled_module):
        assert_value("square", -11, ref=(-11) ** 2, compiled=compiled_module)

    def test_int_locals_negative_exponent(self, compiled_module):
        """``cdef int`` locals must not silently truncate ``x ** -2``."""
        assert compiled_module.neg_pow() == 2 ** -2


class TestDefaultsAndCallForms:
    def test_default_value(self, compiled_module):
        assert compiled_module.scale(3) == 3 * 2
        assert compiled_module.scale(3, 4) == 12

    def test_posonly(self, compiled_module):
        assert compiled_module.pos(2) == 3
        assert compiled_module.pos(2, 9) == 11

    def test_kwonly_with_default(self, compiled_module):
        assert compiled_module.kw() == 6
        assert compiled_module.kw(scale=5) == 10


class TestControlFlow:
    def test_range_sum(self, compiled_module):
        assert compiled_module.runsum(100) == sum(range(100))

    def test_string_anchored_concat(self, compiled_module):
        assert compiled_module.shout("hi") == "hi" + "!"

    def test_elif_chain_values(self, compiled_module):
        for x in (-7, 0, 7):
            assert compiled_module.elif_chain(x) == (1 if x > 0 else (-1 if x < 0 else 0))


class TestBuiltinTypings:
    """sum/min/abs and bool comparisons must compile and stay value-exact."""

    def test_sum_min_abs_cmp(self, compiled_module):
        for a in (-3, 0, 7):
            data = [0.0, 2.5, 0.0, 0.5]
            s = sum(data[:2])
            m = min(data[:2])
            x = abs(a)
            b = bool(a > 0)
            assert compiled_module.sum_abs_cmp(a) == (s, m, x, b)


class TestAccumulatorUpgrade:
    """``int += float`` from a typed array element must stay float-typed."""

    def test_int_accumulator_from_double_elements(self, compiled_module):
        assert compiled_module.acc_from_array() == 6.0

    def test_non_augmented_reassign_from_float_same(self, compiled_module):
        # Bug A: ``total = total + data[i]`` must compile (int->double upgrade)
        assert compiled_module.reassign_acc() == 7.0

    def test_escaped_float_literal_live(self, compiled_module):
        # Bug C: dead-store elimination must not drop the earlier store read by
        # ``x = x + 0.5``; the literal floats must stay Python-exact
        assert compiled_module.escaped_float_lit() == (0.5, 5.25)


class TestNumpyDtypeSemantics:
    def test_int32_typed_values_exact(self, compiled_module):
        # Bug B: int32 -> int[:] keeps values exact
        assert compiled_module.int32_typed_sum() == 4

    def test_arange_float_typed_sum(self, compiled_module):
        assert compiled_module.arange_float_typed() == 3.0

    def test_arange_int64_untyped_values(self, compiled_module):
        assert compiled_module.arange_int_untyped() == (0, 4)

    def test_array_of_ints_untyped_values(self, compiled_module):
        assert compiled_module.array_ints_untyped() == 6

    def test_int_accumulator_from_row_view(self, compiled_module):
        assert compiled_module.row_direct() == 0.0

    def test_accumulator_after_condensed_body(self, compiled_module):
        assert compiled_module.condensed_sum() == 0.0