"""Numbers of the module and tuples from a queue in bodies for arrays.

Both are typed only while it cannot change a result, which is compared with
CPython like in :mod:`test_arrays`.
"""

from __future__ import annotations

import itertools

import pytest

pytest.importorskip("cython")
np = pytest.importorskip("numpy")

from pytopyx.translator import Translator  # noqa: E402

from .test_arrays import BENCH, load, outcome, show  # noqa: E402

SOURCE = '''
import heapq
import numpy as np
from heapq import heappush, heappop as take

WINDOW = 3
SCALE = 0.5
OFFSET = -1
TWICE = 1
if WINDOW:
    TWICE = 2

def smoothing(x):
    n = len(x)
    out = np.zeros(n)
    for i in range(n):
        total = 0.0
        for j in range(WINDOW):
            total += x[(i + j) % n]
        out[i] = total / WINDOW
    return out

def scaled(x):
    s = 0.0
    for i in range(len(x)):
        s += x[i] * SCALE + OFFSET
    return s, WINDOW, SCALE

def shifted(x):
    s = 0.0
    for i in range(len(x)):
        s += x[i + OFFSET] / SCALE
    return s

def twice(x):
    s = 0.0
    for i in range(len(x)):
        s += x[i] * TWICE
    return s

def calls(x, f):
    s = 0.0
    for i in range(len(x)):
        s += x[i] * WINDOW
        f()
    return s

def late(x):
    s = 0.0
    for i in range(len(x)):
        s += x[i] * LATER
    return s

def astar(grid, dist):
    n = len(grid)
    end = n - 1
    queue = [(2 * end, 0, 0, 0)]
    dist[0, 0] = 0
    while queue:
        f, g, x, y = heapq.heappop(queue)
        if x == end and y == end:
            return g
        if dist[x, y] != g:
            continue
        for a, b in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            xx = x + a
            yy = y + b
            if 0 <= xx < n and 0 <= yy < n and grid[xx, yy] == 0 and g + 1 < dist[xx, yy]:
                dist[xx, yy] = g + 1
                heapq.heappush(queue, (g + 1 + 2 * end - xx - yy, g + 1, xx, yy))
    return -1

def fill(grid, x, y):
    stack = []
    stack.append((x, y))
    count = 0
    while len(stack) > 0:
        i, j = stack.pop()
        if grid[i, j] == 0:
            grid[i, j] = 2
            count += 1
            for a, b in [(1, 0), (0, -1)]:
                stack.append((i + a, j + b))
    return count, i, j

def flood(grid):
    stack = []
    stack.append((1, 0))
    count = 0
    while len(stack) > 0:
        i, j = stack.pop()
        if grid[i, j] == 0:
            grid[i, j] = 2
            count += 1
            for a, b in [(1, 0), (0, -1)]:
                stack.append((i + a, j + b))
    return count, i, j

def far(grid, dist):
    queue = [(0, 2**62), (1, 1)]
    out = []
    while queue:
        k, big = take(queue)
        big = big * 4
        out.append((k, big))
        if k < 3:
            heappush(queue, (k + 3, big))
        dist[k % 2, 0] += grid[0, k % 2]
    out.append(grid[k, big])
    return out

def shared(grid, dist):
    queue = [(0, 1)]
    other = queue
    s = 0
    while queue:
        i, j = queue.pop()
        s += grid[i, j]
        if s < 3 and i == 0:
            other.append((1.0, 0))
        dist[0, 0] = s
    return s

def mixed(grid, dist):
    queue = [(0, 0), (True, 1), (1, 0)]
    out = []
    while queue:
        i, j = heapq.heappop(queue)
        out.append((i, j))
        dist[0, j] = grid[0, j]
    return out

def empty(grid, dist):
    queue = [(0, 0)]
    for k in range(3):
        i, j = queue.pop()
        dist[i, j] = grid[i, j] + k
    return i, j
'''


@pytest.fixture(scope="module", params=[True, False], ids=["annotations", "exact"])
def modules(request, tmp_path_factory):
    out = tmp_path_factory.mktemp("loops")
    source = out / "loops_source.py"
    source.write_text(SOURCE, encoding="utf-8")
    translator = Translator(cross_module=False, trust_annotations=request.param)
    translator.translate(source, out / "pyx" / "loops_source.pyx")
    bench = load("bench", BENCH)
    return load("loops_source", source), bench.build(
        out / "pyx" / "loops_source.pyx", out / "bin"), translator


def vectors():
    f = np.array([1.5, -2.0, 3.25, 0.1, 1e300, -7.0])
    return [
        f, f[::-1], f[:0], f[:1], np.array([np.nan, np.inf, -0.0]), f.astype(np.float32),
        np.arange(5), np.arange(5, dtype=np.int32), f > 0, f + 1j, list(f), [1, 2, 3], (), None,
    ]


VALUES = [3, 1, 0, -2, 2**70, True, 2.0, 0.0, 0.5, -0.0, float("nan"),
          np.float64(0.0), np.float32(2.5), np.int64(3), None, "a"]


@pytest.mark.parametrize("name", ["smoothing", "scaled", "shifted", "twice", "late"])
def test_numbers_of_the_module(modules, name):
    python, compiled, _ = modules
    for variable in ("WINDOW", "SCALE", "OFFSET", "TWICE", "LATER"):
        old = getattr(python, variable, None)
        for value, x in itertools.product(VALUES, vectors()):
            if name == "smoothing" and variable == "WINDOW" and value == 2**70:
                continue  # as many iterations
            for module in (python, compiled):
                setattr(module, variable, value)
            assert outcome(getattr(compiled, name), (x,)) == outcome(
                getattr(python, name), (x,)), (variable, value, x)
        for module in (python, compiled):
            if variable == "LATER":
                delattr(module, variable)
            else:
                setattr(module, variable, old)


def test_deleted_number(modules):
    for name in ("smoothing", "scaled"):
        results = []
        for module in modules[:2]:
            old = module.WINDOW
            del module.WINDOW
            results.append([outcome(getattr(module, name), (x,)) for x in vectors()])
            module.WINDOW = old
        assert results[0] == results[1]


def test_number_changed_by_a_call(modules):
    results = []
    for module in modules[:2]:
        def change(module=module):
            module.WINDOW += 1

        results.append(show(module.calls(np.ones(4), change)))
        module.WINDOW = 3
    assert results[0] == results[1]


def boards():
    rng = np.random.default_rng(3)
    grid = (rng.random((9, 9)) < 0.2).astype(np.int64)
    grid[0, :] = grid[:, -1] = 0
    dist = np.full((9, 9), 10**6)
    small = np.array([[0, 1], [0, 0]])
    return [
        (grid, dist), (grid.T, dist[::-1]), (grid.astype(np.int32), dist.astype(np.int32)),
        (grid.astype(float), dist.astype(float)), (grid.astype(np.int8), dist),
        (grid, dist[:3]), (small, small * 0 + 50), (small[:0], small), (grid.tolist(), dist),
        (small.astype(np.int32), small), (np.ones(3), small), (None, small),
    ]


@pytest.mark.parametrize("name", ["astar", "far", "shared", "mixed", "empty"])
def test_queues(modules, name):
    python, compiled, _ = modules
    for args in boards():
        assert outcome(getattr(compiled, name), args) == outcome(
            getattr(python, name), args), args


def test_stack(modules):
    python, compiled, _ = modules
    for (grid, _), x, y in itertools.product(
        boards(), [0, 1, -1, 2**40, 2**70, 1.0, True, np.int64(1)], [0, 2]
    ):
        args = (grid, x, y)
        assert outcome(compiled.fill, args) == outcome(python.fill, args), args
    for grid, _ in boards():
        assert outcome(compiled.flood, (grid,)) == outcome(python.flood, (grid,)), grid


def test_what_gets_a_body(modules):
    types = modules[2].inferencer
    source = modules[2].result_source
    bodies = {f.qual: f.fast_arrays for f in types._facts}
    assert all(bodies[n] for n in ("smoothing", "scaled", "shifted", "astar", "flood"))
    # The list has another name there, and numbers of any type go in here.
    assert not bodies["shared"] and not bodies["fill"]
    assert "'WINDOW' in globals()" in source and "'SCALE' in globals()" in source
    # A call may change the number, and this one is assigned twice.
    checked = {n for name in ("calls", "twice") for b in bodies[name] for n in b.checks}
    assert not checked & {"WINDOW", "TWICE"}

