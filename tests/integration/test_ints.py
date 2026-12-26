"""Compiled functions must calculate with ints exactly as CPython does."""

from __future__ import annotations

import shutil
import sys

import pytest

pytest.importorskip("cython")

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_arrays import BENCH, load, outcome  # noqa: E402

SOURCE = '''
def random_numbers(n):
    seed = 42
    out = []
    for i in range(n):
        seed = (seed * 1103515245 + 12345) % 2147483648
        out.append(seed % 100)
    return out, seed

def divide(xs):
    n = len(xs) - 5
    out = []
    while n < 9:
        n += 1
        out.append((n // 3, n % 3, n // -3, n % -3, -n, ~n, n ** 2, n / 4, 1 << (n + 9),
                    f"{n:03}", "%d" % n, n or 0.5, n in (1, 2), n.bit_length(), n == 1.0))
    return out, n

def by_zero(xs, k):
    n = len(xs)
    m = n - 3
    while n < 9:
        n += 1
    return (n // m, n % m) if k else n / m

def big(xs):
    n = 9007199254740993
    x = float(len(xs)) + 9007199254740991.0
    hits = 0
    while hits < 5:
        hits += 1
        n += 1
        if x < n - 2 and n > x and not x == n - hits:
            hits += 1
    return n, x, hits, x + n, n * n, n * 1024, n - x

def edge(xs):
    x = float(len(xs)) + 9007199254740989.0
    n = 9007199254740993
    m = 9007199254740900
    hits = 0
    while m < n:
        m += 1
        n += 2
        n -= 2
        if m > n - 9:
            hits += 1
    return n > x, n == x, x < n, hits

def constants():
    n = 4611686018427387000
    m = n
    for i in range(3):
        m = n - i
    return m + n, m * 2, m + n + n, -m - n - n, abs(-m), max(m, n) - min(m, -n)

def pick(xs, flag):
    a = len(xs)
    b = -a
    c = 0
    for x in xs:
        c = a if flag else b
        a += 1 if c < 3 else 2
        b = min(b, c - 1)
    return a, b, c, abs(b - a) - 100, max(a, 0, c), (a if flag else 1.5), [a, b][c > 1]

def typed(xs):
    n: int = 0
    m = 0
    while (m := m + 1) < 5:
        n += m % 2
    return n, m, type(n), isinstance(m, int), "ab" * n, {n: m}, xs[m - 5:n]

def matcher(xs):
    n = len(xs)
    for x in xs:
        n += 1
    MATCH
    return n

def generate(xs):
    n = 0
    for x in xs:
        n += 1
        yield n, x
    return n

def listed(xs):
    return list(generate(xs))

def failing(xs):
    n = 0
    try:
        for x in xs:
            n += 1
            if n == 3:
                raise ValueError
    except ValueError:
        n -= 10
    else:
        n += 100
    finally:
        n += 1000
    return n

def unbound(xs):
    for x in xs:
        n = 1
    while n < 5:
        n += 1
    return n

def bubble(xs):
    xs = list(xs)
    n = len(xs)
    swaps = 0
    for i in range(n):
        last = n - i - 1
        for j in range(last):
            k = j + 1
            if xs[j] > xs[k]:
                xs[j], xs[k] = xs[k], xs[j]
                swaps += 1
    return xs, swaps
'''
MATCH = """match n:
        case 0: return "none"
        case 4 | 6: return "some"
        case int(): return "int" """
SOURCE = SOURCE.replace("MATCH", MATCH if sys.version_info >= (3, 10) else "pass")

LISTS = [(), [5], [3, 1, 2], "hello", list(range(20, 0, -3)), (0.5, -1, 2**80, True), 7]
CALLS = [
    *(("random_numbers", n) for n in (0, 1, 50, "x")),
    ("constants",),
    *((name, xs) for xs in LISTS for name in (
        "divide", "big", "edge", "typed", "matcher", "listed", "failing", "unbound", "bubble")),
    *((name, xs, flag) for xs in LISTS for flag in (0, 1) for name in ("by_zero", "pick")),
]


@pytest.fixture(scope="module", params=[True, False], ids=["annotations", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("ints")
    source = out / "ints_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=request.param)
    translator.translate(source, out / "pyx" / "ints_source.pyx")
    bench = load("bench", BENCH)
    return load("ints_source", source), bench.build(
        out / "pyx" / "ints_source.pyx", out / "bin"), translator


def test_same_as_python(modules):
    python, compiled, _ = modules
    for name, *args in CALLS:
        expected = outcome(getattr(python, name), args)
        assert outcome(getattr(compiled, name), args) == expected, (name, args)


def test_the_ints_are_typed(modules):
    typed = {
        (f.qual, name) for f in modules[2].inferencer._facts
        for name, kind in f.kinds.items() if kind == "long"
    }
    assert typed >= {
        ("random_numbers", "seed"), ("by_zero", "n"), ("big", "hits"), ("edge", "n"), ("bubble", "swaps"),
        ("bubble", "last"), ("bubble", "k"),
    }, typed
