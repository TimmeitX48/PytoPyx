"""Compiled functions must treat numpy arrays exactly as CPython does.

``SOURCE`` runs as plain Python and compiled, in both translation modes.
Results are compared by type and ``repr``, exceptions by type, and the
arguments are compared afterwards because functions write to them.
"""

from __future__ import annotations

import importlib.util
import itertools
import shutil
import sys
import warnings
from pathlib import Path

import pytest

pytest.importorskip("cython")
np = pytest.importorskip("numpy")

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

BENCH = Path(__file__).resolve().parents[2] / "tooling" / "bench.py"
SOURCE = '''
import math
import numpy as np

def total(a):
    s = 0.0
    for i in range(len(a)):
        s += a[i]
    return s

def total_int(a):
    s = 0
    for i in range(len(a)):
        s += a[i] * 1.5
    return s

def mean(a):
    s = 0
    for i in range(len(a)):
        s = s + a[i]
    return s / len(a)

def divide(a, b):
    out = []
    s = 1.0
    for i in range(len(a)):
        s += a[i] / b[i] - b[i] * 2.0
        out.append(s)
    return out, s / 0.0

def maybe_zero(a, b):
    s = 0.0
    t = 0.0
    for i in range(len(a)):
        if a[i] > 1e300:
            s += a[i] * 2.0 + b[i]
            t += a[i] * 2.0 + b[i]
    return 1.0 / s + t

def modulo(a, b):
    s = 0.0
    for i in range(len(a)):
        s = a[i] % b[i] + a[i] % -3.0
        a[i] = s
    return s

def modulo_in_place(a, b):
    for i in range(len(a)):
        a[i] %= b[i]
        b[i] /= a[i] + 1.0
        a[i] -= 1
        a[i] *= 2
    return a

def swap(a):
    x = 0.0
    y = 1.5
    for i in range(len(a)):
        x, y = y, x * 0.5 + a[i] * a[i]
    return x, y, [x], {"y": y}

def rows(p, dt):
    for i in range(len(p)):
        x, y, z = p[i]
        x += y * dt + z
        p[i, 0], p[i, 1] = y, x
        if not (x > 0 and y > 0.5) or z:
            p[i, 2] = -x * abs(y) + min(x, y)
    return p

def reversed_index(a):
    s = 0.0
    for i in range(1, len(a) + 1):
        s += a[-i] * i * i
    return s

def too_far(a):
    s = 0.0
    for i in range(len(a) + 1):
        a[i] = a[i] * 2.0 + s
        s = a[i]
    return s

def stencil(u, n):
    m = u.shape[1]
    out = np.zeros_like(u)
    for i in range(1, u.shape[0] - 1):
        for j in range(1, m - 1):
            out[i, j] = (u[i-1, j] + u[i+1, j] + u[i, j-1] + u[i, j+1]) / 4 - u[i, j] * n
    return out

def matmul(a, b, n):
    c = np.zeros((n, n))
    for i in range(n):
        for j in range(n):
            s = 0.0
            for k in range(n):
                s += a[i, k] * b[k, j]
            c[i, j] = s
    return c

def histogram(a, bins):
    for i in range(len(a)):
        if a[i] == 0:
            bins[0] += 1
        else:
            bins[a[i]] += 1
    return bins

def int_math(g, h):
    for i in range(g.shape[0]):
        for j in range(g.shape[1]):
            if g[i, j] == 3:
                h[i, j] = 7
            h[i, j] *= g[i, j] - 1
            h[i, j] -= 5
    return h

def int_values(a):
    big = 0
    seen = []
    for i in range(len(a)):
        v = a[i]
        if v == 1:
            big = i
        seen.append((v, v + 1, v * v, v / 2, v // 2, v % 3, -v, v > 1))
    return big, seen, a[big] + 1

def objects(a):
    out = []
    for i in range(len(a)):
        x = a[i]
        y = x * 2.0 - 1.0
        z = y * y + x * x - y * x
        w = z * 0.5 + y * 0.25 + x
        w = w * w - z * z
        w = w * w - z * z
        w = w * w - z * z
        out.append((x, y > 1, f"{y}", int(x) if x == x and abs(x) < 9e9 else None,
                    float(y), math.sqrt(abs(w)) if w == w else w))
    return out, sum([a[0]] + [1])

def three(a):
    s = 0
    for i in range(a.shape[0]):
        for j in range(a.shape[1]):
            for k in range(a.shape[2]):
                s += a[i, j, k] * (i * j - k)
    return s

def errors(a, b):
    n = 0
    s = 0.0
    try:
        for i in range(len(a)):
            s += a[i] * 2.0 - a[i] * a[i]
            n += 1
            s = s + b[i]
    except IndexError:
        return "short", n, s
    finally:
        a[0] = s
    return n, s

def choose(a, flag):
    x = 1.0
    for i in range(len(a)):
        x = a[i] * 2.0 if a[i] > 1 else a[i] + 1.0
        x = x if flag else 0.0
        a[i] = x * x + a[i]
    return x

def newton(a, eps=1e-9):
    x = 1.0
    n = 0
    while abs(x * x - a[0]) > eps and n < 50:
        x = x - (x * x - a[0]) / (2.0 * x)
        n += 1
    return x, n

def is_none(a, b=None):
    s = 0.0
    if b is None:
        b = np.ones(len(a))
    for i in range(len(a)):
        s += a[i] * b[i] + a[i] * a[i]
    return s if a is not None else None

class Body:
    def move(self, p, dt):
        self.last = 0.0
        for i in range(len(p)):
            p[i, 0] += p[i, 1] * dt - p[i, 0] * 0.1
            self.last = p[i, 0]
        return self.last

def move(p, dt):
    return Body().move(p, dt)

def shared(a):
    b = a.copy()
    view = a[::2]
    for i in range(len(a)):
        a[i] = b[i] * 2.0 + view[0]
    return b, view

def flat(a, w, h):
    s = 0.0
    for y in range(h):
        for x in range(w):
            k = y * w + x
            s += a[k] - a[(y * w + x + 1) % len(a)]
    return s, k

def clamped(u, r):
    n = u.shape[0]
    m = u.shape[1]
    worst = 0
    for i in range(n):
        up = max(0, i - r)
        for j in range(m):
            left = max(j - 1, 0)
            if u[up, j] < u[i, left]:
                worst = max(worst, abs(i - j) - 3)
            u[i, j] = u[up, left] * 0.5 + min(i, j)
    return worst, n, m, u

def peak(a):
    best = -1e300
    where = -1
    count = 0
    for i in range(len(a)):
        if a[i] > best:
            best = a[i]
            where = i
            count += 1
    return where, count, count / 3, where // 2, a[where], [where] * 2

'''


def one_dimensional():
    f = np.array([1.5, -2.0, 0.0, 3.25, 1e10, 0.1])
    i = np.array([0, 1, 3, 2, 1])
    ro = f.copy()
    ro.flags.writeable = False
    return [
        f, f[::-1].copy(), f[::2], f[::-1], np.zeros(0), np.zeros(1), -f * 1e-320,
        np.array([np.nan, np.inf, -np.inf, -0.0, 1e308, 5e-324]),
        i.astype(np.int64), np.array([2**62, 2**62 - 1, -2**63, 1, 0], dtype=np.int64),
        f.astype(np.float32), i.astype(np.int32), i.astype(np.uint64), i > 1, f.astype(">f8"),
        f + 1j, f.astype(object), ro, np.ma.array(f, mask=f > 2), np.array(1.0),
        list(f), [1.5, 2, True, 4.0, 5.0, 6.0], (1, 2, 3), [], "abc", None, {0: 1.0, 1: 2.0},
        np.ones((3, 2)), 5,
    ]


def two_dimensional():
    rng = np.random.default_rng(1)
    f = rng.uniform(-2, 2, (4, 3))
    g = rng.integers(0, 5, (4, 4)).astype(np.int64)
    return [
        f, f.T, np.asfortranarray(f), f[:, ::-1], rng.uniform(-2, 2, (4, 4)), f[:0], g,
        g.astype(np.float64), f.astype(np.float32), np.zeros((3, 3)), np.full((3, 3), np.nan),
        f.tolist(), np.matrix(f), np.ones(3), None,
    ]


def copied(x):
    if isinstance(x, (np.ndarray, list, dict)) and not np.ma.isMaskedArray(x):
        y = x.copy()
        if isinstance(x, np.ndarray):
            if x.ndim and x.strides != y.strides:  # keep strided inputs strided
                base = np.zeros([2 * n for n in x.shape], x.dtype)
                y = base[tuple(slice(None, None, 2) for _ in x.shape)]
                y[...] = x
            y.flags.writeable = x.flags.writeable
        return y
    return x.copy() if np.ma.isMaskedArray(x) else x


def show(x) -> str:
    if isinstance(x, np.ndarray):
        return f"{type(x).__name__} {x.dtype} {x.shape} {[show(v) for v in x.ravel().tolist()]}"
    if isinstance(x, (tuple, list)):
        return f"{type(x).__name__}({', '.join(map(show, x))})"
    if isinstance(x, dict):
        return f"dict({', '.join(show(i) for i in x.items())})"
    return f"{type(x).__name__}:{x!r}"


def outcome(func, args) -> str:
    args = [copied(a) for a in args]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            result = show(func(*args))
        except Exception as exc:
            result = type(exc).__name__
    return f"{result} | {' | '.join(map(show, args))}"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module", params=[True, False], ids=["annotations", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("arrays")
    source = out / "arrays_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=request.param)
    translator.translate(source, out / "pyx" / "arrays_source.pyx")
    bench = load("bench", BENCH)
    return load("arrays_source", source), bench.build(
        out / "pyx" / "arrays_source.pyx", out / "bin"), translator


ONE = ["total", "total_int", "mean", "swap", "reversed_index", "too_far", "int_values",
       "objects", "newton", "is_none", "shared", "peak"]
TWO = ["divide", "maybe_zero", "modulo", "modulo_in_place", "histogram", "errors"]


def calls():
    a1, a2 = one_dimensional(), two_dimensional()
    for name in ONE:
        yield name, [(a,) for a in a1]
    for name in TWO:
        yield name, list(itertools.product(a1, a1))
    yield "choose", list(itertools.product(a1, [True, False]))
    for name in ("rows", "stencil", "move"):
        yield name, list(itertools.product(a2, [0.5, 2, np.float64(0.25), None, True, 2**70]))
    yield "flat", list(itertools.product(a1, [0, 2, 3, -1, 2**31, 2**70, 1.0], [0, 2, True]))
    yield "clamped", list(itertools.product(a2, [1, 0, -1, 2, 2**70, 0.5]))
    yield "matmul", list(itertools.product(a2, a2, [0, 1, 3, 4, 2.0, np.int64(2)]))
    yield "int_math", list(itertools.product(a2, a2))
    yield "three", [(np.arange(24.0).reshape(2, 3, 4),), (np.arange(24).reshape(2, 3, 4),),
                    (np.zeros((2, 0, 3)),), (np.ones((2, 2)),), (np.zeros((1, 1, 1)),)]


@pytest.mark.parametrize("name, arguments", list(calls()), ids=[n for n, _ in calls()])
def test_same_as_python(modules, name, arguments):
    python, compiled, _ = modules
    for args in arguments:
        expected = outcome(getattr(python, name), args)
        assert outcome(getattr(compiled, name), args) == expected, (name, args)


def test_overlapping_arguments(modules):
    python, compiled, _ = modules
    for name in ("divide", "modulo_in_place", "errors"):
        results = []
        for module in (python, compiled):
            a = np.arange(1.0, 9.0)
            with np.errstate(all="ignore"):
                results.append(show(getattr(module, name)(a[:-1], a[1:])) + show(a))
        assert results[0] == results[1], name


def test_every_function_gets_an_array_body(modules):
    translator = modules[2]
    without = {
        f.qual for f in translator.inferencer._facts
        if f.fast_arrays is None and f.qual not in ("move", "is_none")
    }
    assert without == {"int_values", "shared"}  # mostly need the objects
