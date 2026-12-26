"""The benchmark kernels, compiled, must return exactly what CPython returns."""

from __future__ import annotations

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
    table = tmp_path / "results.csv"
    result = subprocess.run(
        [sys.executable, str(BENCH), "--rounds", "1", "--csv", str(table)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(table.read_text(encoding="utf-8").splitlines()) == 12
