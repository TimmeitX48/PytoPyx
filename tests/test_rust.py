"""Tests for the Rust/PyO3 backend: lib.rs generation and (gated) native
build integration."""

from __future__ import annotations

from pathlib import Path

import ast
import pytest

from pytopyx.backends import RustPyO3Backend
from pytopyx.compilers import CompilerError, build_rust
from pytopyx.compilers.rust_build import discover_rust_tools
from pytopyx.inferencer import TypeInferencer
from pytopyx.translator import Translator

HAS_RUST = bool(discover_rust_tools()["cargo"])
requires_rust = pytest.mark.skipif(
    not HAS_RUST,
    reason="Rust toolchain (cargo) not available on this machine",
)


def _write_tmp(src: str) -> Path:
    import tempfile

    tmp = tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", delete=False, encoding="utf-8"
    )
    try:
        tmp.write(src)
    finally:
        tmp.close()
    return Path(tmp.name)


def _render_src(src: str, module_name: str = "demo_module"):
    """Run the full analysis pipeline and render lib.rs for *src*."""
    t = Translator(backend="rust")
    t.translate(_write_tmp(src), dest=None)
    backend = RustPyO3Backend(t.inferencer, module_name=module_name)
    out = backend.generate(t.tree, t.result_annotations)
    return out, backend.need_slow


# ---------------------------------------------------------------------------
# Unit: rendering
# ---------------------------------------------------------------------------


def test_hot_arithmetic_native():
    out, need_slow = _render_src(
        "def mul(a: float, b: float) -> float:\n    return a * b"
    )
    assert "fn mul(" in out  # rust name of 'mul'
    assert "PyResult<f64> {" in out
    assert "(a * b)" in out
    assert not need_slow


def test_hot_loop_range_native():
    out, _ = _render_src(
        "def total(n: int) -> int:\n"
        "    s = 0\n"
        "    for i in range(n):\n"
        "        s = s + i\n"
        "    return s"
    )
    assert "for i in 0..n {" in out
    assert "let mut s: i64" in out
    assert "*args, **kwargs" not in out


def test_hot_if_elif_else_native():
    out, _ = _render_src(
        "def classify(x: int) -> int:\n"
        "    if x > 0:\n        return 1\n"
        "    elif x == 0:\n        return 0\n"
        "    else:\n        return -1"
    )
    assert "else if (x == 0) {" in out
    assert "return Ok(-1);" in out


def test_hot_while_native():
    out, _ = _render_src(
        "def down(n: int) -> int:\n"
        "    i = n\n"
        "    while i > 0:\n"
        "        i = i - 1\n"
        "    return i"
    )
    assert "while (i > 0) {" in out


def test_true_division_to_float():
    out, _ = _render_src(
        "def ratio(a: int, b: int) -> float:\n    return a / b"
    )
    assert "as f64) /" in out
    assert "PyResult<f64>" in out


def test_division_by_variable_falls_back():
    out, need_slow = _render_src(
        "def odd(a: int, b: int) -> int:\n    return a // b"
    )
    assert need_slow
    assert "*args, **kwargs" in out


def test_call_falls_back_to_slow():
    out, need_slow = _render_src(
        "def run() -> float:\n"
        "    return step()\n"
        "def step() -> float:\n"
        "    return 1.5"
    )
    assert need_slow
    assert "module.getattr(\"run\")?" in out


def test_module_members_proxied():
    out, need_slow = _render_src(
        "SCALE = 2\n"
        "def hot(x: int) -> int:\n    return x * SCALE"
    )
    # multiply by SCALE (a Name not typed as arg / local) falls back.
    assert need_slow
    assert "m.add(\"SCALE\"," in out


def test_snake_rename_for_pascalcase():
    out, _ = _render_src(
        "def calcFaster(x: float) -> float:\n    return x * 2.0"
    )
    assert "fn calc_faster(" in out
    assert "name = \"calcFaster\"" in out


def test_main_guard_skipped():
    out, need_slow = _render_src(
        "def f(x: int) -> int:\n    return x\n"
        'if __name__ == "__main__":\n    f(1)'
    )
    assert out.count("add_function(") == 1
    assert not need_slow


# ---------------------------------------------------------------------------
# Unit: backend seam
# ---------------------------------------------------------------------------


def test_rust_backend_reuses_tree_directly():
    tree = ast.parse(
        "def f(x: int) -> int:\n    return x + 1\n"
        "GAP = 7\n"
        "def g() -> int:\n    return GAP"
    )
    ti = TypeInferencer()
    ti.infer(tree)
    backend = RustPyO3Backend(ti, module_name="direct")
    out = backend.generate(tree, [])
    assert "fn direct(m: &Bound<'_, PyModule>)" in out
    assert backend.need_slow


# ---------------------------------------------------------------------------
# Integration (needs a real Rust toolchain)
# ---------------------------------------------------------------------------


_INTEG_SRC = (
    "def mandelbrot(cx: float, cy: float, max_iter: int) -> int:\n"
    "    zx = 0.0\n"
    "    zy = 0.0\n"
    "    i = 0\n"
    "    while i < max_iter:\n"
    "        t = zx * zx - zy * zy + cx\n"
    "        zy = 2.0 * zx * zy + cy\n"
    "        zx = t\n"
    "        if zx * zx + zy * zy > 4.0:\n"
    "            return i\n"
    "        i = i + 1\n"
    "    return max_iter\n"
    "\n"
    "def classify(x: int) -> int:\n"
    "    if x > 0:\n        return 1\n"
    "    elif x == 0:\n        return 0\n"
    "    else:\n        return -1\n"
    "\n"
    "def total(n: int) -> int:\n"
    "    s = 0\n"
    "    for i in range(n):\n"
    "        s = s + i\n"
    "    return s\n"
    "\n"
    "def slower(a: int) -> float:\n"
    "    total = 0.0\n"
    "    for i in range(a):\n"
    "        total = total + helper()\n"
    "    return total\n"
    "def helper() -> float:\n"
    "    return 10.0\n"
    "\n"
    'GREETING = "hello from rust"\n'
)


@requires_rust
def test_rust_build_and_import(tmp_path, monkeypatch):
    src = tmp_path / "rustpkg.py"
    src.write_text(_INTEG_SRC, encoding="utf-8")

    out_dir = tmp_path / "build"
    built = build_rust(src, out_dir)
    assert built.name == ("rustpkg.pyd" if sys.platform == "win32" else "rustpkg.so")
    assert built.is_file()
    assert (out_dir / "_rustpkg_slow.py").is_file()

    sys_path_before = None
    import sys

    saved = sys.path[:]
    sys.path.insert(0, str(out_dir))
    try:
        from rustpkg import (
            GREETING,
            classify,
            helper,
            mandelbrot,
            slower,
            total,
        )
    finally:
        sys.path[:] = saved

    assert classify(5) == 1
    assert classify(0) == 0
    assert classify(-3) == -1
    assert total(10) == 45
    assert total(0) == 0
    assert mandelbrot(0.0, 0.0, 1000) == 1000
    assert mandelbrot(0.355, 0.355, 256) == 27
    assert slower(3) == 30.0
    assert helper() == 10.0
    assert GREETING == "hello from rust"

    # Numpy / Cython untouched: only the Rust module was produced.
    assert not (out_dir / "rustpkg.pyc").exists()


@requires_rust
def test_rust_build_rejects_no_toolchain_when_cargo_missing(tmp_path):
    from pytopyx.compilers import rust_build

    src = tmp_path / "a.py"
    src.write_text("def f(x: int) -> int:\n    return x\n", encoding="utf-8")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(rust_build.shutil, "which", lambda *a, **k: None)
    try:
        with pytest.raises(CompilerError, match="Rust toolchain"):
            build_rust(src, tmp_path / "b")
    finally:
        monkeypatch.undo()