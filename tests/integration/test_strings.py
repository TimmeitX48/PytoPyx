"""Characters that are numbers in C must behave like the strings they are.

``SOURCE`` runs as plain Python and compiled, in both translation modes, and
the results are compared by type and ``repr`` like in :mod:`test_arrays`.
"""

from __future__ import annotations

import itertools
import re
import shutil
import sys

import pytest

pytest.importorskip("cython")
pytest.importorskip("numpy")  # tooling/bench.py needs it

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_arrays import BENCH, load, outcome  # noqa: E402

SOURCE = '''
SPACES = " \\t"

def tokens(text):
    out = []
    cur = ""
    for ch in text:
        if ch.isalpha():
            cur += ch
        elif cur:
            out.append(cur)
            cur = ""
    if cur:
        out.append(cur)
    return out

def classes(text):
    out = []
    for ch in text:
        out.append((ch.isalpha(), ch.isdigit(), ch.isalnum(), ch.isspace(),
                    ch.isdecimal(), ch.isnumeric(), ch.islower(), ch.isupper()))
    return out

def strings(text):
    out = []
    for ch in text:
        if ch == "x" or ch != "y" and ch < "z" or ch.isspace() or "a" <= ch <= "f":
            out.append((ch, ch.upper(), ch.lower(), ch * 2, ch + ch, f"{ch}{ch!r:>9}",
                        "%s-%5s" % (ch, ch), [ch], {ch: ch}, len(ch), ch[0], ch[-1:],
                        ch.encode("utf-8", "replace"), ch.istitle(), ch.isprintable(),
                        max(ch, "b"), min("b", ch), hash(ch) == hash(ch + ""), ch.join("ab"),
                        str(ch), repr(ch), isinstance(ch, str), type(ch).__name__))
    return out

def truth(text):
    n = 0
    for ch in text:
        if ch:
            n += 1
        if not ch:
            n += 100
        if ch and ch != "a":
            n += 10
        if ch == "a" or ch:
            n += 1000
        while ch and n < 5 and ch != "b":
            n += 1
    return n, "a" if text else "b"

def first_true(text):
    i = 0
    n = 0
    while i < len(text):
        if text[i]:
            n += 1
        if not text[i] or text[i] == "a":
            n += 10
        i += 1
    return n

def numbers(text):
    n = 0
    out = []
    for ch in text:
        if "0" <= ch <= "9":
            n = n * 10 + int(ch)
            out.append(ord(ch) - 48)
        else:
            out.append(ord(ch))
    return n, out

def membership(text, group):
    out = []
    for ch in text:
        out.append((ch in "aeiou", ch not in "aeiou", ch in "", ch in ("a", "b"),
                    ch in ["a"], ch in {"a", "c"}, ch in ("a", "bc"), ch in (),
                    ch in SPACES, ch in group, "a" in ch, ch in text, ch == group))
    return out

def after_loop(text):
    for ch in text:
        if ch == "b":
            break
    return ch

def bound_before(text):
    ch = ""
    for ch in text:
        if ch == "b":
            break
    return ch, ch == "b"

def previous(text):
    prev = " "
    n = 0
    for ch in text:
        if prev == " " and ch != " ":
            n += 1
        prev = ch
    return n, prev

def skip(text, pos):
    while pos < len(text) and text[pos] in SPACES + "ab":
        pos += 1
    return pos

def number_at(text, pos=0):
    start = pos
    while pos < len(text) and text[pos].isdigit():
        pos += 1
    if start == pos:
        return None, pos
    return int(text[start:pos]), pos

def backwards(text, pos):
    out = []
    while text[pos] != "a":
        out.append(text[pos])
        pos -= 1
    return out, pos

def indexes(text, i):
    out = []
    for k in range(3):
        out.append((text[i], text[i] == "a", text[i].isalpha(), text[-1] < "c", text[k]))
    return out

def counted(text):
    out = []
    for i, ch in enumerate(text):
        if ch == "a" and i > 0:
            out.append((i, ch, i * i, i / 2, text[i - 1] == ch))
    return out

def rebound(text):
    if text is None:
        return "none"
    text = text.strip()
    n = 0
    for ch in text:
        text = text + "!"
        if ch == "a":
            n += 1
    return n, text

def changed(text):
    out = []
    for ch in text:
        if ch == "a":
            ch = "long"
        elif ch.isdigit():
            ch = ch + "0"
        out.append(ch)
    return out

def copies(text):
    a = b = text[0]
    out = []
    for i in range(len(text)):
        a = text[i]
        c = a
        if a == b or c > b:
            out.append((a, b, c))
        b = a
    return out, a, b

def walrus(text):
    i = 0
    out = []
    while i < len(text) and (c := text[i]) != "b":
        if c == "a" or c.isspace():
            out.append(c)
        i += 1
    return out, i

def ternary(text):
    out = []
    for i in range(len(text)):
        c = text[i]
        d = text[i + 1] if i + 1 < len(text) else ""
        e = c if c > "b" else "b"
        out.append(c == "a" and d == "a")
        out.append((d or "none", e, c or 1, c == "a" or c))
    return out

def errors(text):
    out = []
    for ch in text:
        try:
            if ch == "a":
                raise ValueError(ch)
            out.append(ch.isdigit() and int(ch) / 0)
        except (ValueError, ZeroDivisionError) as exc:
            out.append((type(exc).__name__, str(exc), ch))
    return out

def edited(parts):
    i = 0
    while i < len(parts) - 1:
        if parts[i] == "a" and parts[i + 1] != " ":
            parts[i + 1] = "  "
        i += 1
    return parts

def edited_copy(parts):
    n = 0
    for x in parts:
        if x == "a":
            n += 1
            other = parts
            other[0] = "bc"
            del other[n]
    return n

def appended(parts):
    n = 0
    for x in parts:
        if x == "a" and n < 3:
            n += 1
            parts.append("b")
            parts.missing = 1
    return n

def codes(x):
    out = []
    for f in (lambda: ord(x), lambda: [ord(c) for c in x], lambda: ord(x) * 2 ** 40 * 2 ** 40,
              lambda: ord(x) or 1, lambda: ord("ab"), lambda: ord(b"a"), lambda: ord(x[:2])):
        try:
            out.append(f())
        except (TypeError, ValueError) as exc:
            out.append((type(exc).__name__, "ord() expected a character" in str(exc)))
    return out

def code(x):
    n = ord(x)
    return n, n + 1, ord(x) - 48, ord(x) * ord(x), ord(x) / 2, max(ord(x), 0.5), -ord(x)

def padded(x):
    return ("%s-%5s|%-5s|%5d|%5r|%.1s" % (x, x, x, 3, x, "xyz"), "%5s" % x if x else x,
            "%*s" % (6, x), "%5a|%5.1s" % (x, x))

def literal(n):
    out = []
    for ch in "abc\\0é😀":
        if ch != "b":
            out.append((ch, ch.isalpha(), ch in "a\\0"))
    word = "text"
    i = 0
    while i < n:
        if word[i] == "t":
            out.append(word[i])
        i += 1
    return out

def closure(text):
    out = []
    for ch in text:
        if ch == "a":
            out.append(lambda: ch)
    return [f() for f in out]

def same(text):
    n = 0
    for ch in text:
        if ch is None:
            n += 1
        if ch == "a":
            n += 10
    return n

def pairs(text, other):
    n = 0
    for a in text:
        for b in other:
            if a == b:
                n += 1
            elif a < b:
                n += 100
    return n

class Reader:
    def __init__(self, text):
        self.text = text
        self.pos = 0

    def word(self, text, end):
        out = ""
        while self.pos < len(text) and text[self.pos] != end:
            out += text[self.pos]
            self.pos += 1
        return out, self.pos

def reader(text, end):
    return Reader(text).word(text, end)
'''

if sys.version_info >= (3, 10):
    SOURCE += '''
def matched(text):
    out = []
    for ch in text:
        if ch == " ":
            continue
        match ch:
            case "a" | "b":
                out.append(1)
            case "\\0":
                out.append(2)
            case other:
                out.append(other)
    return out
'''


class Text(str):
    """Iterates and indexes in its own way, so it is no plain string."""

    def __iter__(self):
        return iter(["a", "bc", ""])

    def __getitem__(self, i):
        super().__getitem__(i)  # an index outside is an error as usual
        return "bc" if i == 1 else "a"


TEXTS = [
    "", "a", "b", "abc", "ab ba  a12b", "  a1\tb\n", "\0", "a\0b", "0٣५²½", "éßǅΣ", "日本 語a",
    "😀a\U0010ffff", "\ud800a", "x" * 40 + "a" + "é" * 3, "aaaa",
]
OTHERS = [None, 5, b"ab 1", ["a", "bc", "", 1], ("a", "b"), {"a": 1}, Text("abc"), iter("ab")]
SECOND = [0, 1, -1, 3, 99, -99, True, 1.0, None, 2**70, -(2**63), "a", "ab", "", slice(0, 2)]

ONE = [
    "tokens", "classes", "strings", "truth", "first_true", "numbers", "after_loop",
    "bound_before", "previous", "number_at", "counted", "rebound", "changed", "copies", "walrus",
    "ternary", "edited", "edited_copy", "appended", "padded", "codes", "code", "errors", "closure", "same",
    *(["matched"] if sys.version_info >= (3, 10) else []),
]
TWO = ["membership", "skip", "number_at", "backwards", "indexes", "pairs", "reader"]


@pytest.fixture(scope="module", params=[True, False], ids=["annotations", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("strings")
    source = out / "strings_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=request.param)
    translator.translate(source, out / "pyx" / "strings_source.pyx")
    bench = load("bench", BENCH)
    return load("strings_source", source), bench.build(
        out / "pyx" / "strings_source.pyx", out / "bin"), translator


def check(modules, name, *args):
    """Iterators are used up, so both calls get their own."""
    python, compiled, _ = modules

    def fresh():
        return [iter("ab") if type(a) is type(iter("ab")) else a for a in args]

    def result(module):
        return re.sub(" at 0x[0-9a-fA-F]+", "", outcome(getattr(module, name), fresh()))

    assert result(compiled) == result(python), (name, args)


@pytest.mark.parametrize("name", ONE)
def test_one_argument(modules, name):
    for text in [*TEXTS, *OTHERS]:
        check(modules, name, text)


@pytest.mark.parametrize("name", TWO)
def test_two_arguments(modules, name):
    for text, second in itertools.product([*TEXTS, *OTHERS], SECOND):
        check(modules, name, text, second)


def test_literals(modules):
    for n in (0, 3, 4, 5):
        check(modules, "literal", n)


def test_every_character(modules):
    """The C functions agree with Python about all of Unicode."""
    python, compiled, _ = modules
    text = "".join(map(chr, range(sys.maxunicode + 1)))
    assert compiled.classes(text) == python.classes(text)


def test_characters_are_typed(modules):
    pyx = modules[2].result_source
    for name in ("tokens", "previous", "numbers", "counted"):
        body = pyx.split(f"def {name}(")[1].split("\ndef ")[0]
        assert "cdef Py_UCS4" in body, name
    body = pyx.split("def number_at(")[1].split("\ndef ")[0]
    assert "cdef Py_ssize_t pos__s" in body


def test_mostly_needed_as_strings(tmp_path):
    """A character that goes into a dictionary stays a string."""
    source = tmp_path / "count.py"
    source.write_text(
        "def count(text):\n    d = {}\n    for ch in text:\n        if ch != ' ':\n"
        "            d[ch] = d.get(ch, 0) + 1\n            d[ch * 2] = ch\n    return d\n",
        encoding="utf-8")
    translator = Translator()
    translator.translate(source)
    assert "Py_UCS4" not in translator.result_source
