#!/usr/bin/env python3
"""Measure how fast the modules PytoPyx generates are.

    python tooling/bench.py                      CPython, PytoPyx, typed by hand
    python tooling/bench.py --old ../PytoPyx-old also another PytoPyx checkout
    python tooling/bench.py --csv results.csv    also write the table to a file
    python tooling/bench.py --old DIR --max-slowdown 1.4
                                                 fail if a task got slower than that

Every call gets fresh copies of the same inputs; copying is not measured.  The
variants run in random order, the table shows medians in milliseconds.  The
output of PytoPyx must be identical to that of CPython, types included.
"""

from __future__ import annotations

import argparse
import csv
import importlib.util
import os
import random
import shutil
import statistics
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
SAMPLES = REPO / "tests" / "samples" / "bench"
sys.path.insert(0, str(REPO / "src"))

from pytopyx.compilers import build_pyd, find_compiler  # noqa: E402


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def translate(source: Path, checkout: Path, out: Path) -> Path:
    """Translate *source* with the PytoPyx found in *checkout*."""
    out.mkdir(parents=True, exist_ok=True)
    pyx = out / f"{source.stem}.pyx"
    subprocess.run(
        [sys.executable, "-m", "pytopyx", str(source), str(pyx), "--no-log", "--quiet"],
        env={**os.environ, "PYTHONPATH": str(checkout.resolve() / "src")}, check=True,
    )
    return pyx


def build(pyx: Path, out: Path):
    """Compile *pyx* with the optimization level PytoPyx uses and load it."""
    out.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        return load(pyx.stem, build_pyd(pyx, out))
    c_file = out / f"{pyx.stem}.c"
    binary = out / (pyx.stem + sysconfig.get_config_var("EXT_SUFFIX"))
    subprocess.run([sys.executable, "-m", "cython", "-3", str(pyx), "-o", str(c_file)], check=True)
    subprocess.run(
        [os.environ.get("CC", "cc"),
         *(["-bundle", "-undefined", "dynamic_lookup"] if sys.platform == "darwin"
           else ["-shared", "-fPIC"]),
         "-O2", "-DNDEBUG", "-ffp-contract=off",
         f"-I{sysconfig.get_path('include')}", str(c_file), "-o", str(binary), "-lm"],
        check=True,
    )
    return load(pyx.stem, binary)


def inputs(benchmarks) -> "dict[str, dict[str, tuple]]":
    """Arguments of every measured function, by module."""
    rng = np.random.default_rng(42)

    def states(n, k):
        p = rng.uniform(-5, 5, (n, k))
        p[:, 1] = rng.uniform(0, 1, n)
        return p

    particles = states(100_000, 4)
    bodies = states(10_000, 6)
    agents = rng.random((1000, 3)) * [1000, 1000, 12] + [0, 0, 5]
    food = rng.random((64, 2)) * 1000
    grid = (rng.random((128, 128)) < 0.25).astype(np.int64)
    grid[0, :] = 0
    grid[:, -1] = 0
    circles = rng.random((4000, 3)) * [2000, 2000, 4] + [0, 0, 1]
    circles = circles[circles[:, 0].argsort()]
    u, v, m = benchmarks.build_inputs()
    return {
        "workload": {
            "particles": (particles, 1 / 60),
            "bodies": (bodies, 1 / 60),
            "bots": (agents, food),
            "project": (rng.uniform(-1, 1, (100_000, 3)), np.zeros((100_000, 2))),
            "astar": (grid, np.full(grid.shape, 1_000_000, dtype=np.int64)),
            "car": (200_000, 0.01, 0.0),
            "collisions": (circles,),
            "matmul": (rng.random((64, 64)), rng.random((64, 64)), 64),
        },
        "benchmarks": {
            "dot_product": (u, v),
            "smoothing": (u,),
            "frobenius_norm": (m,),
            "count_words": ("The quick, brown fox jumps over 7 lazy dogs. " * 4000,),
            "crc32": (bytes(range(256)) * 100,),
            "list_dot": (u.tolist(), v.tolist()),
        },
    }


def run(func, args):
    """Result of the call, the arguments it may have changed, milliseconds."""
    args = tuple(a.copy() if isinstance(a, np.ndarray) else a for a in args)
    start = time.perf_counter_ns()
    result = func(*args)
    ms = (time.perf_counter_ns() - start) / 1e6
    return (result, args), ms


def same(a, b, exact: bool) -> bool:
    if isinstance(b, tuple):
        return type(a) is tuple and len(a) == len(b) and all(
            same(x, y, exact) for x, y in zip(a, b))
    if not exact:
        return np.allclose(a, b, rtol=1e-10, atol=1e-10)
    if type(a) is not type(b):
        return False
    if isinstance(b, np.ndarray):
        return a.dtype == b.dtype and np.array_equal(a, b)
    return a == b


def measure(funcs, call, rounds: int, order: random.Random, task: str) -> "dict[str, float]":
    """Median time of every variant in milliseconds."""
    expected, _ = run(funcs["python"], call)
    times = {n: [] for n in funcs}
    for _ in range(rounds):
        for n in order.sample(list(funcs), len(funcs)):
            got, ms = run(funcs[n], call)
            if not same(got, expected, exact=n != "manual"):
                raise SystemExit(f"error: {task}: {n} differs from CPython")
            times[n].append(ms)
    return {n: statistics.median(t) for n, t in times.items()}


def slowdown(medians, limit: float, again) -> float:
    """How many times slower than the old version a task is.

    Other programs disturb a measurement, so one above *limit* counts only if
    it is confirmed by two more, which *again* makes."""
    worst = medians["pytopyx"] / medians["old"]
    for _ in range(2):
        if worst <= limit:
            break
        medians = again()
        worst = min(worst, medians["pytopyx"] / medians["old"])
    return worst


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rounds", type=int, default=11, help="calls per variant (default: 11)")
    parser.add_argument("--old", type=Path, metavar="DIR", help="PytoPyx checkout to compare with")
    parser.add_argument("--max-slowdown", type=float, metavar="N",
                        help="exit with 1 if a task takes N times as long as with --old")
    parser.add_argument("--csv", type=Path, metavar="FILE", help="write the table to FILE")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be at least 1")
    if args.max_slowdown is not None and not args.old:
        parser.error("--max-slowdown needs --old")
    if args.old and not (args.old / "src" / "pytopyx").is_dir():
        parser.error(f"no PytoPyx checkout in {args.old}")
    if sys.platform == "win32" and find_compiler() is None:
        parser.error("no C compiler found")

    names = ["python", "pytopyx", "manual"] + (["old"] if args.old else [])
    rows = [["task", *names, "python/pytopyx", *(["old/pytopyx"] if args.old else [])]]
    order = random.Random(17)
    slower = []
    # Windows keeps loaded modules locked until the program ends.
    work = tempfile.TemporaryDirectory(
        prefix="pytopyx-bench-",
        **({"ignore_cleanup_errors": True} if sys.version_info >= (3, 10) else {}))
    try:
        tmp = Path(work.name)
        originals = {n: load(n, SAMPLES / f"{n}.py") for n in ("workload", "benchmarks")}
        # Cython writes the C file next to the source.
        manual = build(Path(shutil.copy(SAMPLES / "manual.pyx", tmp)), tmp / "manual")
        print(" ".join(f"{h:>15}" for h in rows[0]))
        for name, tasks in inputs(originals["benchmarks"]).items():
            variants = {"python": originals[name], "manual": manual}
            code = {}
            for key, checkout in (("pytopyx", REPO), ("old", args.old)):
                if checkout:
                    pyx = translate(SAMPLES / f"{name}.py", checkout, tmp / key / "pyx")
                    code[key] = pyx.read_text(encoding="utf-8")
                    variants[key] = build(pyx, tmp / key)
            check = args.max_slowdown is not None and code["pytopyx"] != code["old"]
            for task, call in tasks.items():
                funcs = {n: getattr(variants[n], task) for n in names if hasattr(variants[n], task)}
                medians = measure(funcs, call, args.rounds, order, task)
                row = [task, *(f"{medians[n]:.3f}" if n in medians else "" for n in names)]
                row += [f"{medians[n] / medians['pytopyx']:.2f}" for n in ("python", "old")
                        if n in medians]
                rows.append(row)
                print(" ".join(f"{c:>15}" for c in row), flush=True)
                if check:
                    ratio = slowdown(medians, args.max_slowdown, lambda: measure(
                        funcs, call, 3 * args.rounds, order, task))
                    if ratio > args.max_slowdown:
                        slower.append(f"{task} takes {ratio:.2f} times as long as before")
    finally:
        try:
            work.cleanup()
        except OSError:  # Python 3.9 on Windows
            pass
    if args.csv:
        with args.csv.open("w", newline="", encoding="utf-8") as f:
            csv.writer(f, lineterminator="\n").writerows(rows)
    for line in slower:
        print(f"error: {line}", file=sys.stderr)
    return 1 if slower else 0


if __name__ == "__main__":
    sys.exit(main())
