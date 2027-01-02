"""Compiled ``match`` statements must choose, bind and fail like CPython's."""

from __future__ import annotations

import collections
import re
import shutil
import sys

import pytest

pytest.importorskip("cython")
if sys.version_info < (3, 10):
    pytest.skip("no match statement", allow_module_level=True)

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_arrays import BENCH, load  # noqa: E402

SOURCE = '''
import array, collections, enum, types
from dataclasses import dataclass

@dataclass
class Point:
    x: object
    y: object = 0

class Color(enum.Enum):
    RED = 1
    BLUE = 2

class Keys:
    A = B = "a"

class NotATuple: __match_args__ = ["x"]
class NotStrings: __match_args__ = (1,)
class Twice:
    __match_args__ = ("x", "x")
    x = 1
class Empty: pass
class MyInt(int): pass
class Meta(type):
    def __instancecheck__(cls, obj): return obj == 5
class Five(metaclass=Meta): pass

LOG = []
class Seq(collections.abc.Sequence):
    """Shorter or longer than it says."""
    def __init__(self, items, length=None):
        self.items, self.length = items, len(items) if length is None else length
    def __len__(self): LOG.append("len"); return self.length
    def __getitem__(self, i): return self.items[i]
class Noisy:
    def __init__(self, value): self.value = value
    def __eq__(self, other): LOG.append(other); return self.value == other

# assigned in one case and again in a later one
def sequence(x):
    match x:
        case [a, b]: y = 1
        case _: y = 2
    return y

def mapping(x):
    match x:
        case {"k": v}: y = v
        case {}: y = "empty"
        case _: y = None
    return y

def klass(x):
    match x:
        case Point(x=0, y=b): y = b
        case Point(a, b) if a == b: y = "same", a
        case Point(a): y = a
        case int(n) | str(n): y = n, n
        case _: y = "other"
    return y

def unset(x):
    match x:
        case [a]: y = a
        case 5: y = 5
    return y

def items(x):
    match x:
        case []: return "nothing"
        case [_]: return "one"
        case [1, 2, *_]: return "1 2"
        case [*_, 9]: return "ends with 9"
        case [first, *_, 8]: return first
        case [[a, b], [c, *d]]: return a, b, c, d
        case [a, *rest, b] if len(rest) > 1: return a, rest, b
        case (a, b, c): return c, b, a
        case [*all]: return all
    return "no sequence"

def values(x):
    match x:
        case None: return "None"
        case True: return "True"
        case -1 | 1.5 | 2+3j: return "number"
        case "a" | b"a": return "a"
        case Color.RED: return "red"
        case Color.BLUE | 7: return "blue"
        case 1: return 1

def nested(x):
    match x:
        case {"type": "circle", "r": (int() | float()) as r, **more}: return "circle", r, more
        case {"type": ("box" | "rect") as kind, "size": [w, h]}: return kind, w, h
        case {"at": Point(0, y) | Point(y, 0)} if y: return "axis", y
        case {"at": Point(x=Point(x=deep)) as p}: return deep, p
        case {1: one, None: none, -2.5: low}: return one, none, low
        case {**rest}: return rest
        case ([a, 1] | [1, a]) | {"never": a}: return "with 1", a

def guards(x, log):
    match x:
        case n if log.append(n): return "never"
        case [a, b] if a > b: return "falling", a, b
        case [a, c]: pass
        case n if n == 5: return n
    return n, a

def rebound(x):
    match x:
        case [x, 1]: return x
        case {"x": x}: return x
        case x if x == 3: x += 1
        case _: x = [x]
    return x

def loop(xs):
    out = []
    for x in xs:
        match x:
            case "skip": continue
            case "stop": break
            case [n, *_] if n: out.append(n)
            case {"k": n}: out.append(-n)
            case _: out.append(x)
    else:
        out.append("end")
    return out

def inner(x):
    match x:
        case [a, b]:
            match a:
                case 1: r = "one"
                case [c]: r = c
                case _:
                    r = b
        case _:
            match type(x).__name__:
                case "int": r = "int"
                case name: r = name
    return r

def numbers(n):
    zero = total = 0
    for i in range(n):
        match i % 5:
            case 0: zero += 1
            case 1 | 2: total += i
            case k: total -= k
    return zero, total

def real(n):
    x = 0.5
    for i in range(n):
        x = x * 2.0
        match x:
            case 1.0: y = 1.5
            case 4: y = 2.5
            case z if z > 100.0: return z
            case _: y = x
        x = y
    return x

def text(s):
    out = []
    for c in s:
        match c:
            case "a" | "b": out.append(1)
            case " ": pass
            case "é": out.append("e")
            case _: out.append(c)
    return out

def strange(x, which):
    match which:
        case 0:
            match x:
                case NotATuple(a): return a
        case 1:
            match x:
                case NotStrings(a): return a
        case 2:
            match x:
                case Twice(a, x=b): return a, b
        case 3:
            match x:
                case Empty(a): return a
        case 4:
            match x:
                case int(a, b): return a
        case 5:
            match x:
                case LOG.append(): return 1
        case 6:
            match x:
                case MyInt(a): return a
                case bool(a): return "bool", a
                case Five(): return "five"
        case 7:
            match x:
                case {Keys.A: 1, Keys.B: 1}: return 1
        case 8:
            match x:
                case Point(x=a, nothing=_): return a
                case object(x=a): return "x", a

def logged(x):
    LOG.clear()
    match x:
        case 1 | 2: r = "1 2"
        case 3: r = "3"
        case [a, b]: r = a, b
        case [a, *b, c]: r = a, b, c
        case _: r = "?"
    return r, LOG[:]

def many(n):
    match n:
MANY
        case _: return "more"

def produce():
    got = None
    while True:
        got = yield got
        match got:
            case [a, b]: got = a + b
            case "end": return "done"
            case str() as s: got = s * 2

def drive(xs):
    g = produce()
    next(g)
    out = []
    try:
        for x in xs: out.append(g.send(x))
    except StopIteration as e: out.append(e.value)
    return out

async def wait(x):
    async def same(): return x
    match await same():
        case [a]: return a
        case _: return None

def run(x):
    try: wait(x).send(None)
    except StopIteration as e: return e.value

def names(x):
    match x:
        case [a, _]: b = a
    return sorted(locals())

class Freed:
    def __init__(self, log): self.log = log
    def __del__(self): self.log.append("freed")

def lifetime():
    log = []
    match Freed(log):
        case int(): pass
        case _: log.append("body")
    match Freed(log), 1:
        case [_, 2]: pass
    log.append("end")
    return log

match [1, (2, 3)]:
    case [a, (b, c)] if a > 1: PICKED = "first"
    case [a, (b, c)]: PICKED = a, b, c

class Scope:
    match PICKED:
        case (1, *rest): size = len(rest)
    match "text":
        case str(text): pass

def left():
    return PICKED, Scope.size, Scope.text, [n for n in (*globals(), *vars(Scope)) if "ptp_match" in n]
'''.replace("MANY", "\n".join(
    f"        case {i} if n: return {i * 7}" if i % 3 else f"        case [{i}, x] if x: return x"
    for i in range(70)))


def calls(m):
    P, Seq = m.Point, m.Seq
    od = collections.OrderedDict(k=1, z=2)
    things = [
        None, True, False, 0, 1, -1, 5, 7, 1.5, 1.0, 2 + 3j, "", "a", "ab", b"a", b"ab", bytearray(b"ab"),
        [], [1], [1, 2], (1, 2), (1, 2, 3), [3, 9], [3, 4, 8], [[1, 2], [3, 4, 5]], [5, 6, 7, 10],
        range(3), collections.deque([1, 2, 5]), {1, 2}, iter([1, 2]), {}, {"k": 1}, od,
        collections.defaultdict(list, a=1), m.types.MappingProxyType({"k": 3}), m.array.array("i", [1, 2]),
        P(0, 5), P(1, 1), P(2, 3), P([1]), P, m.Color.RED, m.Color.BLUE, m.MyInt(5), m.Empty(),
        {"type": "circle", "r": 2, "c": 1}, {"type": "circle", "r": "2"}, {"type": "box", "size": (1, 2)},
        {"at": P(0, 4)}, {"at": P(4, 0)}, {"at": P(0, 0)}, {"at": P(P(7))}, {1: 2, None: 3, -2.5: 4},
        [1, 8], [8, 1], {"never": 3}, {"x": 9}, 3, [9, 1], [2, 1], ["x", 2], [[3], 2], memoryview(b"ab"),
        Seq([1, 2]), Seq([1, 2, 3], 2), Seq([1], 2), Seq([1], 3), Seq([1, 2, 3, 4]),
        m.collections.namedtuple("N", "a b")(1, 2), 10**30, float("nan"),
    ]
    for f in ("sequence", "mapping", "klass", "unset", "items", "values", "nested", "rebound", "inner",
              "names", "many", "run", "logged"):
        for x in things:
            yield f, x
    for x in things:
        yield "guards", x, []
    for v in (1, 2, 3, 4):
        yield "logged", m.Noisy(v)
    yield "loop", [1, "skip", [2], [0], {"k": 3}, "stop", 4]
    yield "loop", [[], "skip"]
    for n in (0, 1, 7, 23):
        yield "numbers", n
        yield "real", n
    yield "real", "x"
    for s in ("", "ab cé\U0001f600", ["a", "bc", 1], 5):
        yield "text", s
    yield "drive", [[1, 2], "x", "end"]
    for which, xs in enumerate((
        [m.NotATuple()], [m.NotStrings()], [m.Twice()], [m.Empty()], [5, "a"], [1],
        [5, m.MyInt(3), True, "5"], [{"a": 1}, {"a": 1, "b": 1}], [P(1), m.Twice(), 3])):
        for x in xs:
            yield "strange", x, which
    for x in [*range(-1, 72), *([i, 2] for i in range(0, 70, 3)), [3, 0]]:
        yield "many", x
    yield ("lifetime",)
    yield ("left",)


def result(func, args) -> str:
    try:
        return re.sub("0x[0-9A-Fa-f]+", "", repr(func(*args)) + repr(args))
    except NameError as exc:  # Cython has other words for it
        return type(exc).__name__
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


@pytest.mark.parametrize("trust", [True, False], ids=["annotations", "exact"])
def test_same_as_python(tmp_path, trust):
    source = tmp_path / "match_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    Translator(cross_module=False, trust_annotations=trust).translate(
        source, tmp_path / "pyx" / "match_source.pyx")
    python = load("match_source", source)
    compiled = load("bench", BENCH).build(tmp_path / "pyx" / "match_source.pyx", tmp_path / "bin")
    for (name, *args), (_, *same) in zip(calls(python), calls(compiled)):
        expected = result(getattr(python, name), args)
        assert result(getattr(compiled, name), same) == expected, (name, args)


def test_builtins_of_the_module(tmp_path):
    source = tmp_path / "own_names.py"
    source.write_text(
        "def len(x): return 99\ndef type(x): return None\ntuple = 5\n"
        "def f(x):\n match x:\n  case [a, int(b)]: return a, b\n  case {'k': v}: return v\n",
        encoding="utf-8")
    Translator().translate(source, tmp_path / "pyx" / "own_names.pyx")
    m = load("bench", BENCH).build(tmp_path / "pyx" / "own_names.pyx", tmp_path / "bin")
    assert m.f((1, 2)) == (1, 2) and m.f({"k": 3}) == 3 and m.f("ab") is None
