"""Loops shared among threads must leave exactly what CPython leaves."""

from __future__ import annotations

import os
import re
import shutil
import sys
import time

import pytest

pytest.importorskip("cython")
np = pytest.importorskip("numpy")

from pytopyx import libm  # noqa: E402
from pytopyx.compilers import build_pyd, find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)

from .test_arrays import BENCH, load, outcome  # noqa: E402

#: numpy 1 has other rules for float32 and int32, they are left to it.
WEAK = int(np.__version__.split(".")[0]) >= 2

SOURCE = '''
import math
import numpy as np

def matmul(a, b, n):
    c = np.zeros((n, n))
    for i in range(n):
        for j in range(n):
            s = 0.0
            for k in range(n):
                s += a[i, k] * b[k, j]
            c[i, j] = s
    return c

def blur(a, b):
    for i in range(1, a.shape[0] - 1):
        for j in range(1, a.shape[1] - 1):
            b[i, j] = (a[i-1, j] + a[i+1, j] + a[i, j-1] + a[i, j+1]) / 4
    return b

def pairs(a):
    hits = 0
    for i in range(len(a)):
        for j in range(i + 1, len(a)):
            d = a[i, 0] - a[j, 0]
            if d > 1.5:
                continue
            if d < -1.9:
                break
            if d * d < a[i, 1] * a[j, 1]:
                hits += 1
    return hits

def roots(a, b):
    total = 0
    for i in range(len(a)):
        b[i, 0] += math.sqrt(a[i, 0]) + math.exp(a[i, 1]) ** 2
        a[i, 1] = math.log(b[i, 0]) * 0.5
        total += 2
    return total, b

def quotient(a, b, x):
    for i in range(len(a) - 1, -1, -1):
        y = x * i - 20.0
        z = 1.0 / y
        b[i, 0], b[i, 1] = a[i, 1] * z, z - a[i, 0] % 0.7
    return b

def wrapped(a, b, n):
    for i in range(len(a)):
        s = 0.0
        for j in range(5):
            s += a[(i + j) % n, 0] * 0.2 + a[(i * j) // n % n, 1] * 0.1
        b[i, 0] = s
    return b

def steps(a, n):
    for t in range(n):
        for i in range(len(a)):
            x = a[i, 0] + a[i, 1] * 0.1
            if x > 1.0:
                x = 2.0 - x
                a[i, 1] *= -0.5
            a[i, 0] = x
    return a

def counts(g, h):
    for i in range(len(g)):
        if g[i] == 3 and h[i] > 2:
            h[i] = i * 100000000
        h[i] += abs(i - 20)
        g[i] -= 1
    return h
'''


#: Every function of ``math`` that is calculated in C, each once in a thread.
MATH = sorted(set(libm.FUNCTIONS) - {"atan2", "copysign", "fmod", "pow", "log"})
SOURCE += "\ndef functions(a, b):\n    for i in range(len(a)):\n" + "".join(
    f"        b[i, {j}] = math.{name}(a[i, {j}] * 0.4)\n" for j, name in enumerate(MATH)
) + "".join(
    f"        b[i, {j}] = math.{name}(a[i, {j}] * 0.4, a[i, 0])\n"
    for j, name in enumerate(["atan2", "copysign", "fmod", "pow"], len(MATH))
) + "        b[i, 40] = math.log(a[i, 2]) + a[i, 3] ** 3\n    return b\n"


@pytest.fixture(scope="module", params=[True, False], ids=["annotations", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("parallel")
    source = out / "parallel_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    pyx = out / "pyx" / "parallel_source.pyx"
    Translator(cross_module=False, trust_annotations=request.param, parallel=True).translate(
        source, pyx)
    # Any amount of work is enough here, and the runs are counted.
    text, changed = re.subn(r"work >= \d+", "work >= 0", pyx.read_text(encoding="utf-8"))
    assert changed == 1
    text = re.sub(r"^( +)(if _ptp_par_\d+:)$", r"\1\2\n\1    RUNS[0] += 1", text, flags=re.M)
    text = re.sub(
        r"^( +)(if _ptp_failures != .*)$", r"\1\2\n\1    RUNS[1] += 1", text, flags=re.M)
    text = text.replace("import numpy as np", "import numpy as np\nRUNS = [0, 0]", 1)
    pyx.write_text(text, encoding="utf-8")
    return load("parallel_source", source), load("bench", BENCH).build(pyx, out / "bin")


def table(kind="f8", size=60, low=-1.0):
    return np.random.default_rng(size).uniform(low, 2, (size, size)).astype(kind)


def one_bad(row, value=-1.0):
    a = table(low=0.1)
    a[row, 0] = value
    return a


CALLS = {
    "matmul": [(table(k), table(k).T.copy(), n) for k in ("f8", "f4") for n in (60, 17, 0)],
    "blur": [(table(k), table(k)) for k in ("f8", "f4")],
    "pairs": [(table(),), (table("f4"),), (table(low=1.0),)],
    "roots": [(table(low=0.1), table(low=0.1)), (table("f4", low=0.1), table("f4", low=0.1))],
    "functions": [(table(low=0.1), table()), (table("f4", low=0.1), table("f4"))],
    "quotient": [(table(), table(), 0.7), (table("f4"), table("f4"), 0.7)],
    "wrapped": [(table(), table(), 60), (table(), table(), 7)],
    "steps": [(table(), 4), (table("f4"), 3)],
    "counts": [(np.arange(50) % 5, np.arange(50)),
               ((np.arange(20) % 5).astype("i4"), np.arange(20, dtype="i4"))],
}


@pytest.mark.parametrize("name", CALLS)
def test_same_as_python(modules, name):
    python, compiled = modules
    for args in CALLS[name]:
        expected = outcome(getattr(python, name), args)
        compiled.RUNS[:] = [0, 0]
        for _ in range(5):
            assert outcome(getattr(compiled, name), args) == expected
        if WEAK or args[0].itemsize == 8:
            assert compiled.RUNS == [5 * (args[1] if name == "steps" else 1), 0]


@pytest.mark.parametrize("name, args", [
    ("roots", (one_bad(0), table(low=0.1))),
    ("roots", (one_bad(31), table(low=0.1))),
    ("roots", (one_bad(59), table(low=0.1))),
    ("quotient", (table(), table(), 0.5)),
    ("counts", ((np.arange(50) % 5).astype("i4"), np.arange(50, dtype="i4"))),
])
def test_exception_in_a_thread(modules, name, args):
    """The arrays are as Python left them when it raised."""
    python, compiled = modules
    expected = outcome(getattr(python, name), args)
    compiled.RUNS[:] = [0, 0]
    assert outcome(getattr(compiled, name), args) == expected
    assert "Error" in expected or not WEAK
    assert compiled.RUNS == [1, 1] or not WEAK


def test_infinity_is_left_to_python(modules):
    """No exception, but the loop runs twice: the counter starts anew."""
    python, compiled = modules
    args = (one_bad(20, float("inf")), table(low=0.1))
    compiled.RUNS[:] = [0, 0]
    assert outcome(compiled.roots, args) == outcome(python.roots, args)
    assert compiled.RUNS == [1, 1]


def test_overlapping_arrays_are_not_shared(modules):
    results = []
    for module in modules:
        memory = table(size=61)
        module.blur(memory[:-1], memory[1:])
        results.append(memory.tobytes())
    assert results[0] == results[1]
    compiled = modules[1]
    compiled.RUNS[:] = [0, 0]
    memory = table(size=61)
    compiled.blur(memory[:-1], memory[1:])
    assert compiled.RUNS == [0, 0]


def test_zero_divisor_is_not_shared(modules):
    python, compiled = modules
    args = (table(), table(), 0)
    assert outcome(compiled.wrapped, args) == outcome(python.wrapped, args)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="there is no fork")
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_forked_process_has_no_threads(modules):
    """The runtime of gcc would wait forever for the threads of the parent."""
    compiled = modules[1]
    a, b = table(), table()
    compiled.blur(a, b)
    child = os.fork()
    if not child:
        compiled.RUNS[:] = [0, 0]
        compiled.blur(a, b)
        os._exit(compiled.RUNS != [0, 0])
    for _ in range(200):
        done, status = os.waitpid(child, os.WNOHANG)
        if done:
            break
        time.sleep(0.05)
    else:
        os.kill(child, 9)
        os.waitpid(child, 0)
        pytest.fail("the forked process hangs")
    assert status == 0


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows")
def test_built_with_msvc(tmp_path):
    compiler = find_compiler("cl")
    if compiler is None or compiler.kind != "cl":
        pytest.skip("no MSVC")
    source = tmp_path / "msvc_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    built = build_pyd(source, tmp_path / "bin", compiler=compiler, parallel=True, cache=False)
    python, compiled = load("msvc_source", source), load("msvc_source", built)
    a, b = table(size=800), table(size=800)
    assert outcome(compiled.blur, (a, b)) == outcome(python.blur, (a, b))
