"""The compiled module must return exactly what CPython returns.

One source file is executed twice, as plain Python and as a compiled ``.pyd``,
and every call is compared by ``repr`` (so ``3`` and ``3.0`` differ) or by the
type of the raised exception.  Add a function to ``SOURCE`` and a call to
``CALLS`` for every miscompilation that is ever found.
"""

from __future__ import annotations

import importlib.util
import re
import sys

import pytest

pytest.importorskip("cython")

from pytopyx.compilers import MODULE_SUFFIX, build_pyd, find_compiler  # noqa: E402

if find_compiler() is None:
    pytest.skip("no C compiler", allow_module_level=True)

SOURCE = '''
import math

class Meta(type):
    tag = "meta"

class WithMeta(metaclass=Meta):
    pass

def meta(): return type(WithMeta).__name__

def squares(n):
    s = 0
    for i in range(n):
        s += i * i
    return s

def fourth_powers(n):
    s = 0
    for i in range(0, n, 1000):
        s += i * i * i * i
    return s

def total(xs):
    t = 0
    for x in xs:
        t += x
    return t

def add(a, b): return a + b
def sign(n): return (-1) ** n
def clamp(k):
    x = -1.5
    x = x * float(k)
    return max(0, x), min(1, max(0, x)), x or 5, (x if k else 7)

def falls_off(x):
    if x > 0:
        return 1.5

def dead_loop():
    n = 0
    while False:
        n = n + 1
    return n

def floor_ops(a, b):
    x = float(a)
    y = float(b)
    q = x // y
    r = x % y
    x //= y
    return q, r, x, divmod(float(a), y), y ** 2, y ** 0.5

def powers(xs): return 10 ** len(xs), 2 ** -len(xs), len(xs) << 70
def hashes(s): return hash(s) * 1000003 == 1000003 * hash(s), len(s) * 10 ** 30

def counters(n):
    out = []
    for i in range(n):
        out.append((i, i / 2, i - 5, -i, i % 3, (i - 5) // 3, i ** 2, 1 << i,
                    f"{i:03}", "%d" % i, i or 0.5, i in (1, 2), i.bit_length()))
    for i in range(10, -10, -3):
        out.append(i * 2 + 1)
    return out

def nested(n):
    out = []
    for i in range(n):
        for j in range(i, n):
            out.append(i * n - j)
        else:
            out.append("else")
    return out

def unbound(c):
    if c:
        q = 1.5
    return q

def last(n):
    i = None
    for i in range(n):
        pass
    return i

state = 1
def bump(flag):
    if flag:
        global state
        state = state + 100
    return state

def read_state():
    x = 1
    x = bump(True)
    return state, x

class A:
    def f(self):
        v = 1.5
        return v

class B:
    def f(self):
        v = "text"
        return v

def same_names(): return A().f(), B().f()

def keyword_names(char, long=1, *int): return char, long, int
def keyword_lambda(): return (lambda char, x=1: char + x)(2)
def shadow(list):
    texts = []
    for i in range(len(list)):
        texts.append(list[i])
    return texts

def annotated(a: int, b: str = 5) -> str: return a + b
def pick(c): return (1, 0.5, 2) if c else (0.5, 1, 2)
def injected():
    globals()["LATE"] = 7
    return LATE
def never(c):
    if c:
        return undefined_name
    return 0

def matcher(x):
    match x:
        case {"k": v, **rest}: return v, rest
        case [a, *r]: return a, r
        case -1: return "neg"
        case int(): return "int"
        case _: return None

def groups():
    try:
        raise ExceptionGroup("g", [ValueError(1), TypeError(2)])
    except* ValueError as e:
        return_value = [str(x) for x in e.exceptions]
    except* TypeError:
        pass
    return return_value

def series(x, n):
    y = 0.0
    out = []
    for i in range(n):
        y = y * x + i / n - x * x
        if y > 1e6:
            return y, x, out
        out.append(x)
    return y, n, out

def newton(a, steps=5):
    """Rebinds its own argument."""
    x = a
    for _ in range(steps):
        a = 0.5 * (x + a / x)
        x -= (x * x - a) / (2.0 * x)
    return a, x

def powers_of(x, n):
    total = 0.0
    for i in range(n):
        total += x ** 2 + x // 3.0 - x % 7.0 + 0.5 * i
    if total > 9007199254740993:
        return "big"

def fmt(d):
    x = 1234.5
    return f"{d['a']!r:>5}|{x:,.2f}|{x!r}|{x}|{{}}|{'q' if d else 'w'}", "%.3f|%s" % (x, x)

def physics(steps):
    x = 0.0
    v = 12.5
    for step in range(steps):
        v -= 9.81 * 0.016
        x += v * 0.016
        if x < 0:
            x = -x
            v = -v * 0.8
    return x, v, math.hypot(x, v), round(x, 3), round(x), int(v), str(v)

def strings(s):
    out = ""
    for c in s:
        out = c + out
    return out, s[0] * 2, out[1:] + s
'''

CALLS = [
    ("meta",), ("squares", 0), ("squares", 100000), ("fourth_powers", 10**6),
    ("total", [1.5, 2.5]), ("total", [2**31, 1]), ("total", []),
    ("add", 1, 2), ("add", "a", "b"), ("add", [1], [2]), ("add", 1, "b"),
    ("sign", 2), ("sign", 3), ("sign", -1), ("clamp", 1), ("clamp", 0), ("clamp", -3),
    ("falls_off", -1), ("falls_off", 1), ("dead_loop",),
    ("floor_ops", 1.0, 0.1), ("floor_ops", -4, 2), ("floor_ops", 7, -3),
    ("floor_ops", 1, 0), ("floor_ops", 1e300, 1e-300),
    ("powers", [1, 2, 3]), ("powers", []), ("hashes", "pytopyx"),
    ("counters", 12), ("counters", 0), ("nested", 4), ("unbound", 1), ("unbound", 0),
    ("last", 3), ("last", 0), ("read_state",), ("bump", False), ("same_names",),
    ("keyword_names", 1), ("keyword_names", 1, 2, 3), ("keyword_lambda",),
    ("shadow", "abc"), ("annotated", 2), ("annotated", 1.5, 2), ("pick", 1), ("pick", 0),
    ("injected",), ("never", 0), ("never", 1),
    ("matcher", {"k": 1, "z": 2}), ("matcher", [1, 2]), ("matcher", -1), ("matcher", 4),
    ("matcher", None), ("groups",), ("fmt", {"a": "x"}), ("physics", 1000), ("physics", 0),
    ("strings", "héllo"),
    *(("series", x, n) for x in (0.5, -2.0, 3, 2**53, 10**400, True, "s", None, float("nan"), float("inf"))
      for n in (0, 4, 2.0, 2**70 if x is None else 9)),
    *(("newton", a) for a in (2.0, 2, 0.0, 0, -1.0, "s")), ("newton", 2.0, 0), ("newton", 3.0, None),
    *(("powers_of", x, 3) for x in (1.5, 2, 1e200, -0.0, 1e9, 10**200)),
]

# Functions whose syntax the running Python does not know yet.
for _name, _version in (("matcher", (3, 10)), ("groups", (3, 11))):
    if sys.version_info < _version:
        SOURCE = re.sub(rf"def {_name}\(.*?\n\n", "", SOURCE, flags=re.S)
        CALLS = [call for call in CALLS if call[0] != _name]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def outcome(module, name, args):
    try:
        return repr(getattr(module, name)(*args))
    except Exception as exc:
        return type(exc).__name__


@pytest.fixture(scope="module", params=[False, True], ids=["default", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("equiv")
    src = out / "equiv_source.py"
    src.write_text(SOURCE, encoding="utf-8")
    pyd = build_pyd(src, out / "bin", exact=request.param)
    return load("equiv_python", src), load("equiv_source", pyd)


def test_same_results(modules):
    python, compiled = modules
    assert compiled.__file__.endswith(MODULE_SUFFIX)
    differences = []
    for name, *args in CALLS:
        want, got = outcome(python, name, args), outcome(compiled, name, args)
        if want != got:
            differences.append(f"{name}{tuple(args)!r:.60}: python={want:.200} compiled={got:.200}")
    assert not differences, "\n".join(differences)


def test_module_variable_written_from_outside(modules):
    for module in modules:
        module.state = 5
        assert module.bump(False) == 5


NUMERIC = '''
import numpy as np

class Body:
    """A falling body."""
    def __init__(self, x: float, name):
        self.x: float = x
        self.name = name
    def step(self, dt: float):
        self.x += 2 * dt
        return self.x

def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t

def maybe(a: float):
    if a > 0:
        return a

def trapezoid(n):
    ys = np.zeros(n)
    for i in range(n):
        ys[i] = i * 0.5
    acc = 0.0
    for j in range(len(ys)):
        acc += ys[j]
    return acc

def grid(n):
    m = np.ones((n, n))
    s = 0.0
    for i in range(n):
        for j in range(n):
            s += m[i, j] * i
    return s

def normal(n):
    a = np.arange(n)
    return (a * 2).sum(), np.zeros(n).shape
'''


def test_trusted_float_annotations(tmp_path):
    """Annotated floats become C doubles; the values stay equal."""
    pytest.importorskip("numpy")
    src = tmp_path / "numeric_source.py"
    src.write_text(NUMERIC, encoding="utf-8")
    python = load("numeric_python", src)
    compiled = load("numeric_source", build_pyd(src, tmp_path / "bin"))
    for name, *args in [
        ("lerp", 1, 3, 0.25), ("maybe", 2.5), ("maybe", -1), ("trapezoid", 9),
        ("trapezoid", 0), ("grid", 5), ("normal", 4),
    ]:
        assert getattr(compiled, name)(*args) == getattr(python, name)(*args)
    body = compiled.Body(1, "n")
    assert (body.step(0.5), body.x, body.name) == (2.0, 2.0, "n")
    body.extra = 1  # still open like an ordinary object
    assert body.extra == 1 and compiled.Body.__doc__ == "A falling body."
