"""Bit operations, sums of ints and functions for bytes and lists of floats."""

from __future__ import annotations

import random
import shutil
import sys
import zlib

import pytest

pytest.importorskip("cython")

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_arrays import BENCH, load  # noqa: E402

SOURCE = '''
import math
SCALE = 2.5

# -- ints ---------------------------------------------------------------
def generator(n):
    x = 1
    for _ in range(n):
        x = (x * 1664525 + 1013904223) & 0xffffffff
    return x

def xorshift(n):
    x = 2463534242
    for _ in range(n):
        x ^= (x << 13) & 0xffffffff
        x ^= x >> 17
        x ^= (x << 5) & 0xffffffff
    return x

def sums(n):
    s = t = 0
    for i in range(n):
        s += i * i % 7
        t += i
    return s, t

def negative(n):
    out = []
    for i in range(-n, n):
        k = i * 3 - 1
        out.append((k & 255, k | 6, k ^ -5, k >> 2, ~k, -k & 0xff, k & -8, (k & 63) << 40, k // 4, k % 4))
    return out

def halves(n: int):
    steps = digits = 0
    while n:
        digits += n % 10
        n //= 10
        steps += 1
    return steps, digits

def bits(n: int):
    count = 0
    while n > 0:
        n &= n - 1
        count += 1
    return count

def shifted(n, k):
    out = []
    for i in range(n):
        out.append((1 << i, i << k, i >> k, 5 >> i, -5 >> i))
    return out

def flags(a, b):
    out = []
    for i in range(3):
        x = i > a
        y = i < b
        out.append((x & y, x | y, x ^ y, x & 1, ~x, True & True, x << 2))
    return out

def far(n):
    a, b = 1, 0
    for i in range(n):
        a, b = b + 1, (a ^ b) & 0xffffff
        if a > 4294967296 or b == 4294967295:
            return None
    return a, b

def doubling(n):
    x = 3
    for _ in range(n):
        x = (x << 1) ^ 0x1021
    return x

# -- characters: ord() and literals have 32 bits on Windows -------------
def wide(text):
    out = []
    t = 0
    for c in text:
        out.append((ord(c) * 100000, ord(c) << 20, (ord(c) - 48) * 65536 * 4, ord(c) >> 40, -ord(c) * 99999))
        if c != "a":
            t = ord(c) * 100000 + 7
    return out, t

def text_hash(text):
    h = 5381
    for c in text:
        h = ((h << 5) + h + ord(c)) & 0xffffffff
    return h

def number(text):
    n = 0
    for i in range(len(text)):
        n = (n * 10 + (ord(text[i]) - 48)) % 1000000007
    return n

# -- bytes --------------------------------------------------------------
def crc32(data):
    crc = 0xffffffff
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xedb88320
            else:
                crc >>= 1
    return crc ^ 0xffffffff

def adler(data):
    a, b = 1, 0
    for i in range(len(data)):
        a = (a + data[i]) % 65521
        b = (b + a) % 65521
    return b << 16 | a

def mixed(data, key):
    out = []
    for i, b in enumerate(data):
        out.append((b * 3 + i) % 251 ^ key & 255)
        if b == 200:
            out.append(data[-1 - i] * 2)
    return out, data[1:3], data

def outside(data, i):
    s = 0
    for k in range(3):
        s = (s * 3 + data[i + k]) & 0xffff
    return s

# -- lists of floats ----------------------------------------------------
def dot(a, b):
    s = 0.0
    for i in range(len(a)):
        s += a[i] * b[i]
    return s

def zipped(a, b):
    s = 0
    for x, y in zip(a, b):
        s += x * y
    return s

def mean(a):
    s = 0
    for x in a:
        s += x
    return s / len(a)

def variance(a):
    if len(a) < 2:
        raise ValueError("too short")
    n = m = 0
    for x in a:
        n += 1
        m += x
    mean = m / n
    s = 0
    for x in a:
        s += (x - mean) ** 2
    return math.sqrt(s / (n - 1)), s, [s, mean]

def reused(a):
    if len(a) < 2:
        raise ValueError("too short")
    n = m = 0
    for x in a:
        n += 1
        m += x
    m = m / n
    s = 0
    for x in a:
        s += (x - m) ** 2
    return math.sqrt(s / (n - 1)), s, [s, m]

def line(a, b):
    n = sx = sy = 0
    for x, y in zip(a, b):
        n += 1
        sx += x
        sy += y
    if not n:
        return sx, sy
    mx, my = sx / n, sy / n
    top = low = 0
    for x, y in zip(a, b):
        top += (x - mx) * (y - my)
        low += (x - mx) ** 2
    return (top / low if low else None), top, low, my - mx

def product(a):
    p = 1
    for x in a:
        p *= x
    return p, p > 3, 1 / (p + 2), p / 3

def peaks(a, limit):
    found = []
    best = None
    for i, x in enumerate(a):
        if x > limit:
            found.append(i)
            i = 5
        if x * SCALE > 2.0:
            best = x
    return found, best, i

def moving(a, k):
    out = [0.0] * len(a)
    for i in range(len(a)):
        s = 0
        for j in range(max(0, i - k), i + 1):
            s += a[j]
        out[i] = s / (i - max(0, i - k) + 1)
    return out

def last(a):
    for x in a:
        y = x * 2
    return x, y

def whole(a):
    s = 0.0
    for x in a:
        s += x
    return s, a, sum(a)

def writes(a):
    for i in range(len(a)):
        a[i] = a[i] * 2.0
    return a

def calls(a, f):
    s = 0.0
    for x in a:
        s += f(x)
    return s

def grows(a):
    own = a
    s = 0.0
    for x in a:
        s += x
        if len(own) < 9:
            own.append(x + 1.0)
    return s, own

def choose(a):
    return max(a, key=lambda x: -x) if a else None
'''

BIG = 2**63


class Loud:
    """Shows how often it is used."""

    def __init__(self):
        self.log = []

    def __mul__(self, other):
        self.log.append(other)
        return 1.5

    __rmul__ = __radd__ = __add__ = __mul__

    def __repr__(self):
        return f"Loud{self.log}"


def calls():
    for n in (0, 1, 7, 300, -4, 2.0, "x", True):
        for f in ("generator", "xorshift", "sums", "negative", "far", "doubling"):
            yield f, n
    for n in (0, 1, 7, 99, 2**31, 2**52, 2**53, 2**70, 255, 12345678, True):
        yield "halves", n
        yield "bits", n
    yield "bits", -3
    for n, k in ((70, 3), (5, 0), (5, 62), (5, 63), (5, 64), (5, 80), (2, -1), (0, -1)):
        yield "shifted", n, k
    yield "flags", 0, 2
    for s in ("", "a", "12345", "ab\xe9я\U0001f600\U0010ffff", "9" * 30, ["1", "2"], ["ab"], b"12", 5):
        for f in ("wide", "text_hash", "number"):
            yield f, s
    rnd = random.Random(5)
    blobs = [b"", b"\xff", b"123456789", bytes(range(256)), bytes(rnd.randrange(256) for _ in range(300))]
    for d in (*blobs, bytearray(b"ab\xfe"), [1, 2, 300], [1.5], "ab", memoryview(b"a\xff"), None):
        yield "crc32", d
        yield "adler", d
        yield "mixed", d, 77
        yield "line", d, d
        yield "line", d, b"\x05\xff\x00"
        for k in (0, 3, -2, 2**40):
            yield "moving", d, k
        for i in (0, 1, -3, -1, 253, 2**40):
            yield "outside", d, i
    yield "mixed", b"ab", 2**70
    yield "mixed", b"ab", 1.5
    nan, inf = float("nan"), float("inf")
    lists = [
        [], [1.5], [1.0, 2.5, -3.0], [0.1] * 10, [-0.0], [nan, 1.0], [inf, -inf], [1.5, 2], [1, 2.5], [1, 2],
        [1.0, True], [1.0, None], [1.0, "a"], (1.0, 2.0), [1e308, 1e308], [1.0, 2**70], [2.0, 10**400], "ab",
        [float(i) for i in range(40)], [1.0, 1j], [1e200, -1e200], 5,
    ]
    for a in lists:
        for f in ("mean", "variance", "reused", "product", "last", "whole", "writes", "choose"):
            yield f, a
        if a == [-0.0]:
            continue  # below: in Cython 0 + -0.0 is -0.0 if the body is not used
        for b in (lists[2], [1, 2, 3], [0.5] * 50, []):
            yield "dot", a, b
            yield "zipped", a, b
            yield "line", a, b
        for k in (0, 2, 2.5):
            yield "peaks", a, k
            yield "moving", a, k
        yield "calls", a, abs
        yield "calls", a, 3
        if a != "ab":
            yield "grows", a
    for f in ("mean", "product", "peaks", "last"):
        yield (f, [1.0, 2.0, Loud(), 3.0], 1.0)[:3 if f == "peaks" else 2]
    yield "zipped", [1.0, 2.0], [0.5, Loud()]
    yield "zipped", [-0.0], [1.0]
    yield "dot", [-0.0], [1.0]
    yield "moving", [-0.0], 2


def outcome(func, args) -> str:
    args = [list(a) if type(a) is list else a for a in args]
    for a in args:
        for x in a if type(a) is list else ():
            if isinstance(x, Loud):
                x.log.clear()
    try:
        result = repr(func(*args))
    except Exception as exc:
        result = type(exc).__name__
    return f"{result} | {args}"


@pytest.fixture(scope="module", params=[True, False], ids=["annotations", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("sequences")
    source = out / "sequences_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=request.param)
    translator.translate(source, out / "pyx" / "sequences_source.pyx")
    return load("sequences_source", source), load("bench", BENCH).build(
        out / "pyx" / "sequences_source.pyx", out / "bin"), translator


def test_same_as_python(modules):
    python, compiled, _ = modules
    for name, *args in calls():
        expected = outcome(getattr(python, name), args)
        assert outcome(getattr(compiled, name), args) == expected, (name, args)


def test_checksum(modules):
    data = bytes(range(256))
    assert modules[1].crc32(data) == zlib.crc32(data)
    assert modules[1].adler(data) == zlib.adler32(data)


def test_what_gets_a_body(modules):
    facts = {f.qual: f for f in modules[2].inferencer._facts}
    assert {n for n, f in facts.items() if f.fast_bytes} == {
        "crc32", "adler", "mixed", "outside", "moving", "line"}
    assert {n for n, f in facts.items() if f.fast_floats} >= {
        "dot", "zipped", "line", "mean", "variance", "product", "moving"}
    # These could be noticed if they started twice.
    for name in ("whole", "writes", "calls", "grows", "choose"):
        assert facts[name].fast_floats is None, name


def test_ints_stay_in_c(modules):
    facts = {f.qual: f for f in modules[2].inferencer._facts}
    for name, variable in (("generator", "x"), ("xorshift", "x"), ("text_hash", "h"), ("doubling", None)):
        kinds = facts[name].kinds
        assert kinds.get("x") is None if variable is None else kinds[variable] == "long", name
    checks = facts["sums"].fast.checks["n"]
    assert checks[1] == "small" and facts["sums"].fast.facts.kinds["s__c"] == "long"
