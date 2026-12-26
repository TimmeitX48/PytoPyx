"""float32 and int32 arrays: the results of numpy to the last bit."""

from __future__ import annotations

import itertools
import re
import shutil
import sys

import pytest

pytest.importorskip("cython")
np = pytest.importorskip("numpy")

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_arrays import BENCH, load, outcome  # noqa: E402
from .test_arrays import SOURCE as COMMON  # noqa: E402

SOURCE = COMMON + '''
def constants(a, b):
    s = 0.1
    x = a[0] * 2
    for i in range(len(a)):
        x = a[i] + 0.1
        b[i] = x * 3 - b[i] / 7 + i
        s = s * 0.7 + x * 1e30
        if x > 0.1 and s != 0.3 or 0.2 < x <= 2.7:
            s -= 1e-3
    return s, x

def tagged(a, b):
    s = 0
    t = 0.1
    seen = []
    for i in range(len(a)):
        t = t / 3.0 + 0.1
        if t > 0.13333333333333333:
            seen.append(i)
        if a[i] > 1.0:
            s += a[i]
            t = b[i] - s
        t = t * 1.1 % 7.7
    return s, t, 1.0 / (t + 1.0), seen

def powers(a, b):
    s = 0.0
    d = b[0]
    for i in range(len(a)):
        d = a[i] - b[i]
        s += d ** 2 + abs(d) ** 3 - math.sqrt(d * d) + math.cos(d)
        b[i] = max(d, a[i]) + min(d, a[i]) if d > b[i] else -d % 0.3
    return s, d ** 0

def widen(a, h):
    s = 0.0
    for i in range(len(a)):
        s += a[i] * h[i] + h[i] / 3
        a[i] += h[i] * 0.1
        a[i] *= 1.1
        if h[i] == 3:
            a[i] = h[i]
    return s

def wrap(g, h, k):
    p = g[0]
    for i in range(len(g)):
        if g[i] == 1:
            p = g[i] * h[i] + 3
        h[i] = p - g[i] * 7
        h[i] += 2147483647
        g[i] -= k
    return p

def fits(g, k):
    for i in range(len(g)):
        if g[i] == 2:
            g[i] = i
        elif g[i] == 3:
            g[i] = k
        elif g[i] == 4:
            g[i] = k * 2
        elif g[i] < k:
            g[i] += 3000000000
    return g

def made(a, n):
    out = np.zeros(n, dtype=np.float32)
    count = np.zeros(n, dtype=np.int32)
    for i in range(n):
        out[i] = a[i] * 0.1 + 0.1
        count[i] += 1
        out[i] = out[i] * 0.1 + count[i]
    return out, count

def mixed(a, k):
    s = 0
    for i in range(len(a)):
        s += k
        a[i] += k
        a[i] = a[i] * 0.5
    return s, k

def threshold(a, x):
    best = 0.1
    low = 0
    high = []
    for i in range(len(a)):
        y = a[i] * 0.5
        if best < 0.1:
            low = i
        if best == x:
            high.append(i)
        if y > best or y == best:
            best = y
        elif y < -best:
            best = 0.1
    return best, low, high

def big_counters(a, b):
    for i in range(5):
        b[i] = a[i] * 0.5
        a[i] = i * 134217728 * 134217728 + i * 1073741824 + i
    return a

def big_store(g, h):
    for i in range(5):
        if g[i] == 0:
            h[i] = i * 1000000000
        else:
            h[i] += i * 1000000000
        h[i] -= 7
    return h

def subtract(a, g, k):
    s = 0.0
    p = g[0]
    for i in range(len(a)):
        s += a[i] * 0.5 + a[i] * a[i] * k
        if g[i] == 7:
            p = g[i]
        g[i] -= k
    return s, p

def index(a, h):
    s = 0.0
    for i in range(len(h)):
        s += a[h[i]] * 0.5 + a[h[i]] * a[h[i]]
        a[h[i]] = i
    return s

def picked(a, b):
    for i in range(len(a)):
        a[i] *= min(b[i], a[i]) + min(b[0], a[i])
        b[i] = abs(b[i]) * abs(a[i]) - max(a[i], b[i])
    return a
'''


@pytest.fixture(scope="module", params=[True, False], ids=["annotations", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("narrow")
    source = out / "narrow_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=request.param)
    pyx = out / "pyx" / "narrow_source.pyx"
    translator.translate(source, pyx)
    bench = load("bench", BENCH)
    return load("narrow_source", source), bench.build(pyx, out / "bin"), pyx.read_text("utf-8")


FLOATS = [
    [1.5, -0.3, 2.25, 0.1, 7.7], [0.0, -0.0, 1e-3, 5e-7, -3.0],
    [3e38, -1e38, 1e-40, 1e-45, 1.0], [np.nan, np.inf, -1.0, 2.0, -np.inf],
    [0.7, 0.9, -0.2, 16777217.0, 1 / 3],
]
INTS = [[1, 2, 3, 0, 4], [2**31 - 1, -2**31, 1, -7, 3], [100000, -99999, 3, 2, 1]]


def floats(dtype="f4"):
    with np.errstate(all="ignore"):
        rows = [np.array(v).astype(dtype) for v in FLOATS]
    return [*rows, rows[0][::-1], rows[0][:0], np.concatenate(rows)[::2]]


def ints(dtype="i4"):
    rows = [np.array(v).astype(dtype) for v in INTS]
    return [*rows, rows[0][::-1], rows[0][:0]]


def calls():
    f, g = floats(), ints()
    every = [*f, *g, f[0].astype("f8"), f[0].astype(">f4"), g[0].astype("i8")]
    pairs = list(itertools.product(every, every))
    numbers = [1, -2, 0, 2**31 - 1, -2**31, 2**33, 2**70, 0.5, np.int32(3), True, None]
    for name in ("total", "total_int", "mean", "swap", "reversed_index", "objects", "newton",
                 "peak", "int_values", "too_far", "is_none"):
        yield name, [(a,) for a in every]
    for name in ("divide", "modulo", "modulo_in_place", "errors", "histogram", "maybe_zero",
                 "constants", "tagged", "powers", "widen", "index", "big_store", "big_counters",
                 "picked"):
        yield name, pairs
    yield "wrap", list(itertools.product(g, g, numbers))
    yield "subtract", list(itertools.product([*f, f[0].astype("f8")], g, numbers))
    limits = [0.1, float(np.float32(0.1)), 0.05, 1, np.float32(0.1)]
    yield "threshold", list(itertools.product(
        [*f, np.array([0.2, 0.3, -3.0, 0.2, 5.0], "f4")], limits))
    for name in ("fits", "mixed", "made"):
        yield name, list(itertools.product(every, numbers[:7] if name != "made" else [0, 3, 5, 9]))
    square = np.concatenate(f[:5]).reshape(5, 5)
    table = np.arange(25, dtype="i4").reshape(5, 5) % 7
    both = [square, square.T, square[:, :3], table, square.astype("f8"), square[1:, 1:4]]
    for name in ("rows", "stencil", "move", "clamped"):
        yield name, list(itertools.product(both, [0.1, 1, 2, 1e300]))
    yield "matmul", list(itertools.product(both, both, [3, 5]))
    yield "int_math", list(itertools.product(both, both))


@pytest.mark.parametrize("name, arguments", list(calls()), ids=[n for n, _ in calls()])
def test_same_as_numpy(modules, name, arguments):
    python, compiled, _ = modules
    for args in arguments:
        expected = outcome(getattr(python, name), args)
        assert outcome(getattr(compiled, name), args) == expected, (name, args)


def test_bodies(modules):
    """The functions above have to run the bodies they are meant for."""
    source = modules[2]
    for name in ("total", "constants", "tagged", "powers", "matmul", "rows", "made",
                 "threshold", "big_counters", "subtract", "picked"):
        text = re.search(rf"\ndef {name}\(.*?(?=\ndef |\Z)", source, re.S).group()
        assert "const float[:" in text or " float[:" in text, name
        assert "_ptp_is_weak()" in text, name
    for name in ("histogram", "fits", "int_math", "big_store", "subtract"):
        text = re.search(rf"\ndef {name}\(.*?(?=\ndef |\Z)", source, re.S).group()
        assert " int[:" in text and "_ptp_is_weak()" in text, name
