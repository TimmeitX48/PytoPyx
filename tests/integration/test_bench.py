"""The benchmark kernels, compiled, must return exactly what CPython returns."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("cython")
pytest.importorskip("numpy")

from pytopyx.compilers import find_compiler  # noqa: E402

BENCH = Path(__file__).resolve().parents[2] / "tooling" / "bench.py"

if (find_compiler() if sys.platform == "win32" else shutil.which("cc")) is None:
    pytest.skip("no C compiler", allow_module_level=True)


def test_benchmarks_match_python(tmp_path):
    """Code that did not change is not slower, whatever the clock says."""
    table = tmp_path / "results.csv"
    result = subprocess.run(
        [sys.executable, str(BENCH), "--rounds", "1", "--csv", str(table),
         "--old", str(BENCH.parents[1]), "--max-slowdown", "0.0001"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = table.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 15 and lines[0].endswith("old/pytopyx")


def test_slower_code_is_reported(tmp_path):
    old = tmp_path / "old"
    shutil.copytree(BENCH.parents[1] / "src", old / "src",
                    ignore=shutil.ignore_patterns("__pycache__"))
    # A version that writes different code, and a limit nothing can meet.
    main = old / "src" / "pytopyx" / "__main__.py"
    assert main.is_file()
    main.write_text(
        "import sys\nfrom pathlib import Path\nfrom pytopyx.cli import main\n"
        "code = main()\nout = Path(sys.argv[2])\n"
        "out.write_text(out.read_text(encoding='utf-8') + '\\nOLD = 1\\n', encoding='utf-8')\n"
        "sys.exit(code)\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(BENCH), "--rounds", "1", "--old", str(old),
         "--max-slowdown", "0.0001"],
        capture_output=True, text=True,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stderr.count("times as long as before") == 14


def test_slowdown_has_to_be_confirmed():
    spec = importlib.util.spec_from_file_location("bench_module", BENCH)
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)

    def check(*ratios):
        rest = iter([{"pytopyx": r, "old": 1.0} for r in ratios])
        result = bench.slowdown(next(rest), 1.5, lambda: next(rest))
        assert next(rest, None) is None  # no more measurements than needed
        return result

    assert check(1.5) == 1.5
    assert check(3.0, 1.2) == 1.2
    assert check(3.0, 2.5, 1.1) == 1.1
    assert check(3.0, 2.5, 2.8) == 2.5
