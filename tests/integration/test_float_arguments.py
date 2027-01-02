"""Arguments that are calculated with as floats but may be given as ints."""

from __future__ import annotations

import itertools
import math
import shutil
import sys

import pytest

pytest.importorskip("cython")

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.prover import CHECKS  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_arrays import BENCH, load  # noqa: E402

SOURCE = '''
import math

def difference(x, y, n):
    s = 0.0
    for i in range(n):
        s = s * 0.5 + x * 0.25
    return x - y

def dist(x, y, a, n):
    s = 0.0
    for i in range(n):
        dx = x - a
        dy = y - a
        s += math.sqrt(dx * dx + dy * dy)
    return s

def three(x, y, z, n):
    s = 0.0
    for i in range(n):
        s += (x + y + z) * 0.1
    return s

def product(x, y, z, n):
    s = 0.0
    for i in range(n):
        s += math.sqrt(abs(x * y * z))
    return s

# -- the value under another name ---------------------------------------
def grow(x, n):
    h = x
    for i in range(n):
        h += 1
    return h * 0.5 + x * 0.5

def square(x, n):
    h = x
    for i in range(n % 5):
        h *= h
    return h * 0.5

def step(x, y, n):
    h = x
    s = 0.0
    for i in range(n):
        h += y
        s += h * 0.1
    return s

def swapped(x, y, n):
    a = x
    b = y
    s = 0.0
    for i in range(n):
        c = a
        a = b
        b = c
        s = s * 0.5 + a / 3.0
    return s

def negated(x, n):
    h = x
    s = 0.0
    for i in range(n):
        s += math.copysign(1.0, -h)
    return s

def kept(x, n):
    h = x
    s = 0.0
    for i in range(n):
        s += h * 0.5
    return h

def march(height: float, speed: float, slope: float, n):
    drop = slope
    total = 0.0
    for i in range(n):
        y = height
        for j in range(8):
            y += speed * 0.125 - drop * 0.01
            total += y * 0.5
    return total
'''

BIG = 2 ** 53
VALUES = [0, 3, -7, 1.1, -0.0, BIG - 1, BIG - 2, 1 - BIG, 94906267, True, math.nan]
OTHER = [BIG + 1, 10 ** 400, math.inf, 1 + 2j, "a", None]


@pytest.fixture(scope="module")
def modules(tmp_path_factory):
    out = tmp_path_factory.mktemp("float_arguments")
    source = out / "floats_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=False)
    translator.translate(source, out / "pyx" / "floats_source.pyx")
    return load("floats_source", source), load("bench", BENCH).build(
        out / "pyx" / "floats_source.pyx", out / "bin"), translator


def outcome(func, args) -> str:
    try:
        r = func(*args)
        return f"{type(r).__name__} {r!r}"
    except Exception as e:
        return f"{type(e).__name__}: {e}"


@pytest.mark.parametrize("name, size", [
    ("difference", 2), ("dist", 3), ("three", 3), ("product", 3), ("grow", 1), ("square", 1),
    ("step", 2), ("swapped", 2), ("negated", 1), ("kept", 1), ("march", 3),
])
def test_same_as_python(modules, name, size):
    python, compiled, _ = modules
    values = VALUES if size == 3 else VALUES + OTHER
    for args in itertools.product(values, repeat=size):
        for n in (0, 1, 3, 40):
            want = outcome(getattr(python, name), (*args, n))
            assert outcome(getattr(compiled, name), (*args, n)) == want, (args, n)


def test_which_may_be_ints(modules):
    facts = {f.qual: f for f in modules[2].inferencer._facts}

    def in_c(name, *args):
        """Does the C body run for these arguments?"""
        return all(
            eval(CHECKS.get(test, test).format(n), dict(zip(facts[name].fast.checks, args)))
            for n, (_, test) in facts[name].fast.checks.items())

    assert list(facts["difference"].fast.checks) == ["x", "y", "n"]
    for x, y in ((3, 0.5), (0.5, 3), (0.5, 0.5)):
        assert in_c("difference", x, y, 1) and in_c("swapped", x, y, 1), (x, y)
    # An int minus an int is an int.
    assert not in_c("difference", 3, 4, 1) and not in_c("difference", True, 0.5, 1)
    assert in_c("swapped", 3, 4, 1) and in_c("march", 3, 4, 5, 1)
    assert in_c("three", 1, 0.5, 2, 1) and not in_c("three", 1, 2, 0.5, 1)
    assert in_c("dist", 3, 4, 0.5, 1) and in_c("dist", 0.5, 1.5, 0, 1)
    assert not in_c("grow", 3, 1) and not in_c("negated", 3, 1)


def test_ray_tracer_is_in_c():
    translator = Translator(cross_module=False, trust_annotations=False)
    translator.translate(BENCH.parents[1] / "demo" / "raytracer" / "rays.py")
    trace = next(f for f in translator.inferencer._facts if f.qual == "trace")
    checks = trace.fast_arrays[0].checks
    assert {"image", "balls", "zoom", "light_x", "film_height", "top"} <= set(checks)
