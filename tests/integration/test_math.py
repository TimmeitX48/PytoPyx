"""``math`` functions called in C must agree with Python in every bit."""

from __future__ import annotations

import math
import random
import shutil
import struct
import sys

import pytest

pytest.importorskip("cython")
np = pytest.importorskip("numpy")

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.libm import FUNCTIONS  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_bench import BENCH  # noqa: E402
from .test_arrays import load, show  # noqa: E402

ONE = [f for f, n in FUNCTIONS.items() if n == 1]
TWO = [f for f, n in FUNCTIONS.items() if n == 2]

SOURCE = "import math\nfrom math import sin as sine, sqrt\n" + "".join(f'''
def {f}(x):
    y = x * 1.0
    return math.{f}(y) + 0.0 * y, math.{f}(y)
''' for f in ONE) + "".join(f'''
def {f}(x, z):
    y = x * 1.0
    w = z * 1.0
    return math.{f}(y, w) - y * 0.0, math.{f}(y, w)
''' for f in TWO) + '''
def powers(x):
    y = x * 1.0
    z = y
    z **= 3
    return y ** 2, y ** 3, y ** 0, y ** 1, y ** 7, z

def distance(ax, ay, bx, by):
    dx = ax - bx * 1.0
    dy = ay - by * 1.0
    return math.sqrt(dx ** 2 + dy ** 2), sqrt(dx * dx + dy * dy), sine(dx)

def constants():
    x = 0.5
    s = 0.0
    for i in range(20):
        s += math.sin(0.1) + math.exp(1.5) * math.log(3) + math.pow(x, 2) + math.sqrt(i) + x ** 2
    return s

def circle(n):
    x = 1.0
    s = 0.0
    for i in range(n):
        x = math.cos(i * 0.01)
        s += math.sqrt(x ** 2) + x ** 3
    return round(s, 6)

def loop(n):
    x = 0.0
    for i in range(n):
        x += math.sin(x) * math.cos(i) + math.exp(-x * x)
        if math.fabs(x) > 1e3:
            x = math.log(x)
    return x

def shadowed(x):
    math = Fake()
    y = x * 1.0
    return math.sin(y) + y * y

def elements(a, b):
    for i in range(len(a)):
        d = a[i] - b[i]
        b[i] = math.sqrt(d ** 2 + a[i] ** 2) + math.atan2(d, a[i])
        a[i] = d ** 3 - (d * 0.5) ** 4
    return a, b, d ** 2

class Fake:
    def sin(self, x):
        return "fake" if x > 1e300 else 7
'''

VALUES = [
    0.0, -0.0, 1.0, -1.0, 0.5, -0.5, 2.0, 3.0, 709.5, 710.0, -745.0, -746.0, 1e-320, 5e-324,
    1e300, -1e300, 1.7976931348623157e308, 1e22, math.pi, math.pi / 2, -1.0000000000000002,
    math.inf, -math.inf, math.nan, 1, 0, -3, 2**53, 10**400, True, "x", None,
]


def bits(x):
    if isinstance(x, float):
        return "nan" if x != x else struct.pack("<d", x)
    return tuple(map(bits, x)) if isinstance(x, tuple) else repr(x)


def outcome(func, args):
    try:
        return bits(func(*args))
    except Exception as exc:
        return type(exc).__name__, str(exc) if "math" in str(exc) else ""


@pytest.fixture(scope="module", params=[True, False], ids=["annotations", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("math")
    source = out / "math_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=request.param)
    pyx = out / "pyx" / "math_source.pyx"
    translator.translate(source, pyx)
    bench = load("bench", BENCH)
    return load("math_source", source), bench.build(pyx, out / "bin"), pyx.read_text("utf-8")


def randoms(count):
    r = random.Random(3)
    out = [r.uniform(-1, 1) for _ in range(count)]
    out += [r.uniform(-20, 20) for _ in range(count)]
    return out + [r.choice([-1, 1]) * 10 ** r.uniform(-300, 300) for _ in range(count)]


def same(modules, name, *args):
    python, compiled, _ = modules
    expected = outcome(getattr(python, name), args)
    assert outcome(getattr(compiled, name), args) == expected, (name, args)


@pytest.mark.parametrize("name", ONE)
def test_one_argument(modules, name):
    for x in VALUES + randoms(1500):
        same(modules, name, x)


@pytest.mark.parametrize("name", TWO)
def test_two_arguments(modules, name):
    for x in VALUES:
        for y in VALUES:
            same(modules, name, x, y)
    numbers = randoms(1000)
    for x, y in zip(numbers, reversed(numbers)):
        same(modules, name, x, y)
        same(modules, name, abs(x), y % 10)


def test_powers(modules):
    for x in VALUES + randoms(3000):
        same(modules, "powers", x)


def test_other_functions(modules):
    numbers = randoms(300)
    for args in zip(numbers, numbers[1:], numbers[2:], numbers[3:]):
        same(modules, "distance", *args)
    same(modules, "distance", 1, 2, 3, 4)
    same(modules, "distance", math.inf, 0.0, math.inf, 0.0)
    same(modules, "constants")
    for n in (0, 1, 2000):
        same(modules, "loop", n)
        same(modules, "circle", n)
    for x in (1.0, 1e301, 2):
        same(modules, "shadowed", x)


def test_array_elements(modules):
    numbers = np.array([v for v in VALUES[:24]] + randoms(2000))
    results = []
    for module in modules[:2]:
        with np.errstate(all="ignore"):
            try:
                results.append(show(module.elements(numbers.copy(), numbers[::-1].copy())))
            except ValueError as exc:
                results.append(str(exc))
            finite = numbers[np.abs(numbers) < 1e70]
            results.append(show(module.elements(finite.copy(), finite[::-1].copy())))
    assert results[:2] == results[2:]


def test_everything_is_called_in_c(modules):
    for name in FUNCTIONS:
        assert f"_ptp_{name}(y" in modules[2], name
    assert "_ptp_sqrt(x ** 2)" in modules[2] or "_ptp_sqrt(_ptp_float_power(x, 2))" in modules[2]
    assert "_ptp_numpy_power(d" in modules[2]
    assert "_ptp_float_power(dx" in modules[2]
