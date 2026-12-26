"""Bodies without index checks: the same results, and no access outside.

Every array lies between guard zones, which are compared as well.
"""

from __future__ import annotations

import itertools
import shutil
import sys

import pytest

pytest.importorskip("cython")
np = pytest.importorskip("numpy")

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_arrays import BENCH, load, show  # noqa: E402

SOURCE = '''
import numpy as np

def shifted(a, b, n, k):
    s = 0.0
    for i in range(k, n):
        s += a[i - k] * b[i]
        b[i - k] = s
    return s

def ahead(a, b, n, k):
    s = 0.0
    for i in range(n - 1):
        s += a[i + 1] - a[i] * 0.5
        b[i + 1] += s
    return s

def backwards(a, b, n, k):
    s = 0.0
    for i in range(n - 1, -1, -1):
        s += a[i] * b[n - 1 - i]
        a[i] = s
    return s

def clamped(a, b, n, k):
    s = 0.0
    last = len(a) - 1
    for i in range(len(a)):
        s += a[max(i - k, 0)] * b[min(i + 1, last)]
        b[i] = s * 0.5
    return s

def wrapped(a, b, n, k):
    s = 0.0
    for i in range(k):
        for j in range(n):
            s += a[(i * 3 + j) % n] * b[j // 2]
            b[j] = s * 0.25
    return s

def flat(a, b, n, k):
    s = 0.0
    for y in range(n):
        for x in range(k):
            s += a[y * k + x] * 0.5
            b[y] = s + b[y]
    return s

def guarded(a, b, n, k):
    s = 0.0
    for i in range(n):
        s += a[i] * 2.0
        if i + 1 < len(a):
            s += a[i + 1] * 0.5
        if i >= k and b[i - k] > 1.0:
            b[i - k] = s * 0.1
    return s

def remembered(a, b, n, k):
    s = 0.0
    best = 0
    for i in range(len(a)):
        if a[i] > a[best]:
            best = i
    for i in range(k):
        s += b[best] * a[i]
        b[best] = s
    return s, best

def created(a, b, n, k):
    out = np.zeros(n)
    same = np.zeros_like(a)
    twice = b.copy()
    for i in range(n):
        out[i] = a[i] * 2.0 + twice[i]
        same[i] = out[i] - a[i]
        b[i] = same[i] * twice[i]
    return out, same, twice
'''

NAMES = ["shifted", "ahead", "backwards", "clamped", "wrapped", "flat", "guarded",
         "remembered", "created"]


def guarded_array(size, strided):
    step = 2 if strided else 1
    base = np.full(size * step + 16, 777.0)
    view = base[8:8 + size * step:step]
    view[:] = np.arange(size) % 5 * 0.75 - 1.0
    return base, view


@pytest.fixture(scope="module")
def modules(tmp_path_factory):
    out = tmp_path_factory.mktemp("dense")
    source = out / "dense_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=False)
    translator.translate(source, out / "pyx" / "dense_source.pyx")
    bench = load("bench", BENCH)
    return load("dense_source", source), bench.build(
        out / "pyx" / "dense_source.pyx", out / "bin"), translator


@pytest.mark.parametrize("name", NAMES)
def test_same_as_python(modules, name):
    sizes = [(0, 0), (1, 1), (6, 6), (6, 5), (5, 6), (12, 7), (30, 30)]
    for (size_a, size_b), n, k, strided in itertools.product(
        sizes, [-3, 0, 1, 5, 6, 7, 2**40], [-2, 0, 1, 2, 5, 9], [False, True]
    ):
        if n > 1000 and (name == "created" or k <= 0):
            continue  # would take all memory or never end in Python either
        results = []
        for module in modules[:2]:
            base_a, a = guarded_array(size_a, strided)
            base_b, b = guarded_array(size_b, strided)
            try:
                result = show(getattr(module, name)(a, b, n, k))
            except Exception as exc:
                result = type(exc).__name__
            results.append((result, base_a.tolist(), base_b.tolist()))
        assert results[0] == results[1], (name, size_a, size_b, n, k, strided)


def test_overlapping_arrays(modules):
    for name in NAMES:
        results = []
        for module in modules[:2]:
            a = np.arange(12.0) % 5
            results.append((show(getattr(module, name)(a[:8], a[3:11], 6, 1)), a.tolist()))
        assert results[0] == results[1], name


def test_every_function_has_an_unchecked_body(modules):
    assert {
        f.qual for f in modules[2].inferencer._facts
        if f.fast_arrays is not None and f.fast_arrays.twin is not None
    } == set(NAMES)
