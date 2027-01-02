"""Valid Python that Cython rejects unless PytoPyx rewrites or reports it."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import shutil
import subprocess
import sys
import sysconfig

import pytest

from pytopyx.compilers import CompilerError
from pytopyx.compilers.toolkit import _check_reserved, _cythonize
from pytopyx.translator import Translator

needs_pep695 = pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 695 syntax")

DEFAULTS = '''
K = 7

def plain(a=K, K=K): return a, K
def compound(a=[K, (K, 1)], *, b=(lambda: K), c=[x + K for x in [K]], K=3): return a, b(), c, K
def earlier(K=1, a=K): return K, a
def typed(x: float, a=K, K=K): return x, a, K
def star(a=K, *K): return a, K

def outer(n):
    K = n + 0.5
    def inner(a=K, K=K): return a, K
    return inner()

class Outside:
    def m(self, a=K, *, K=K): return a, K

class Inside:
    _K = 8
    def m(self, *, a=_K, _K=_K): return a, _K

short = lambda a=K, K=K: (a, K)

print(plain(), compound(), earlier(), typed(1.0), star(), outer(1))
print(Outside().m(), Inside().m(), short(), plain(1), plain(K=2), plain.__defaults__)
print(sorted(n for n in [*globals(), *vars(Inside)] if "ptp_default" in n))
'''


def translate(tmp_path, code, **options):
    src = tmp_path / "mod.py"
    src.write_text(code, encoding="utf-8")
    t = Translator(**options)
    t.translate(src)
    return t


def compiled_output(tmp_path, pyx):
    """What the module prints when it is imported as an extension."""
    pytest.importorskip("cython")
    cc = shutil.which("cc")
    if sys.platform == "win32" or cc is None:
        pytest.skip("needs a Unix C compiler")
    (tmp_path / "mod.pyx").write_text(pyx, encoding="utf-8")
    subprocess.run([sys.executable, "-m", "cython", "-3", "mod.pyx"], cwd=tmp_path, check=True)
    binary = tmp_path / ("mod" + sysconfig.get_config_var("EXT_SUFFIX"))
    subprocess.run([cc, "-w", "-shared", "-fPIC", *(
        ["-undefined", "dynamic_lookup"] if sys.platform == "darwin" else []), f"-I{sysconfig.get_path('include')}",
                    str(tmp_path / "mod.c"), "-o", str(binary), "-lm"], check=True)
    spec = importlib.util.spec_from_file_location("mod", binary)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
    return out.getvalue()


@pytest.mark.parametrize("trust", [True, False])
def test_default_named_like_a_later_parameter(tmp_path, trust):
    expected = io.StringIO()
    with contextlib.redirect_stdout(expected):
        exec(DEFAULTS, {"__name__": "mod"})
    t = translate(tmp_path, DEFAULTS, trust_annotations=trust)
    assert compiled_output(tmp_path, t.result_source) == expected.getvalue()


def test_other_defaults_stay_as_written(tmp_path):
    source = translate(tmp_path, "K = 1\ndef f(K=K, a=K):\n    return a\n").result_source
    assert "def f(K=K, a=K):" in source
    assert "ptp_default" not in source and "lambda" not in source


@needs_pep695
def test_generic_function_compiles(tmp_path):
    t = translate(tmp_path, (
        "def first[T: int](xs: list[T], default: T = 0) -> T:\n"
        "    found: T = xs[0] if xs else default\n"
        "    return found\n"
        "class Box:\n"
        "    def get[T](self, x: T) -> T: return x\n"
        "print(first([3]), first([]), Box().get(4))\n"
    ))
    assert "[T" not in t.result_source.replace("list[T]", "")
    _check_reserved(t, "mod.py")
    assert compiled_output(tmp_path, t.result_source) == "3 0 4\n"


@needs_pep695
@pytest.mark.parametrize("code, message", [
    ("class Box[T]:\n    pass\n", "line 1: type parameters of class 'Box'"),
    ("x = 1\ntype Pair = tuple[int, int]\n", "line 2: 'type Pair = ...'"),
    ("def f[T](x: T):\n    return isinstance(x, T)\n", "line 1: function 'f' uses"),
    ("def f[T](x):\n    def g(): return T\n    return g\n", "line 1: function 'f' uses"),
])
def test_other_type_parameters_are_reported_before_the_build(tmp_path, code, message):
    t = translate(tmp_path, code)
    assert any(message in w for w in t.warnings)
    with pytest.raises(CompilerError) as error:
        _check_reserved(t, "mod.py")
    assert message in str(error.value)


@pytest.mark.parametrize("code, message", [
    ("def f(x):\n    del x\n    return x\n", "'x' is read where it never has a value"),
    ("def f():\n    x = 1\n    y = lambda: x\n    del x\n    return y\n",
     "cannot delete 'x' because a nested function uses it"),
])
def test_errors_of_cython_are_explained(tmp_path, code, message):
    pytest.importorskip("cython")
    pyx = tmp_path / "mod.pyx"
    pyx.write_text(translate(tmp_path, code).result_source, encoding="utf-8")
    with pytest.raises(CompilerError) as error:
        _cythonize(pyx, tmp_path / "mod.c")
    assert message in str(error.value)


def test_translation_cache_depends_on_the_rewrites():
    from pytopyx.compilers.embed import cache

    assert "cythonsafe.py" in cache._TRANSLATE_IMPL


SIZEOF = '''
import ctypes
from ctypes import sizeof

class P(ctypes.Structure):
    _fields_ = [("a", ctypes.c_int), ("b", ctypes.c_double)]

class Box:
    size = sizeof(P)

class Method:
    def sizeof(self, k=sizeof(ctypes.c_int)): return k, sizeof(P)

def loaded(): return sizeof(P), f"{sizeof(P)}", (lambda: sizeof(P))()
def local():
    sizeof = lambda *a: a
    total = sizeof("abc")
    def inner():
        nonlocal sizeof
        sizeof = max
        return sizeof(1, 2)
    return total, inner(), sizeof(3, 4), [sizeof(i, 7) for i in (6, 8)]
def number():
    sizeof = 0.5
    for i in range(3):
        sizeof += 1.5
    return sizeof
def imported():
    from ctypes import sizeof
    return sizeof(ctypes.c_short)
def caught():
    try:
        raise ValueError(5)
    except ValueError as sizeof:
        return sizeof.args
def keyword(**kw): return kw
def unused(sizeof=3): return 4
def change():
    global sizeof
    sizeof = str
    return sizeof(12)

print(loaded(), local(), number(), imported(), caught(), unused())
print(Box.size, Method().sizeof(), keyword(a=1, sizeof=2, **{"b": 3}), [sizeof for sizeof in (1, 2)])
print(change(), sizeof(3), sizeof is str)
'''


@pytest.mark.parametrize("trust", [True, False])
def test_sizeof_is_no_operator(tmp_path, trust):
    expected = io.StringIO()
    with contextlib.redirect_stdout(expected):
        exec(compile(SIZEOF, "mod", "exec"), {"__name__": "mod"})
    t = translate(tmp_path, SIZEOF, trust_annotations=trust)
    assert not t.generator.unsupported
    assert compiled_output(tmp_path, t.result_source) == expected.getvalue()


@pytest.mark.parametrize("code, line", [
    ("def f(sizeof):\n    return sizeof\n", 1),
    ("x = 1\ng = lambda sizeof: sizeof + 1\n", 2),
    ("class A:\n    sizeof = 4\n", 1),
    ("class A:\n    def sizeof(self): pass\n    size = sizeof\n", 1),
    ("print(sizeof := 3)\n", 1),
    ("sizeof: int = 3\n", 1),
    ("def f():\n    def sizeof(): pass\n    return sizeof\n", 1),
])
def test_sizeof_that_has_to_be_renamed(tmp_path, code, line):
    t = translate(tmp_path, code)
    assert [w for w in t.warnings if w.startswith(f"line {line}: ") and "sizeof" in w]
    with pytest.raises(CompilerError, match="sizeof"):
        _check_reserved(t, "mod.py")


def test_sizeof_elsewhere_changes_nothing(tmp_path):
    code = "import ctypes\ndef f(x):\n    return ctypes.sizeof(x), x.sizeof\n"
    source = translate(tmp_path, code).result_source
    assert "globals" not in source and "ctypes.sizeof(x), x.sizeof" in source
