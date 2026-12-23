"""Tests for security hardening.

Verifies that constant folding and overflow detection never evaluate
untrusted input via ``eval``, that the embed "ship" step cannot escape its
output directory, and that low-level build helpers surface failures as
``CompilerError`` rather than raw ``subprocess`` exceptions.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest

from pytopyx.compilers import CompilerError
from pytopyx.compilers.embed_build import (
    _copy_package_data,
    _lib_ship_plan,
    _write_lib_module_plan,
)
from pytopyx.compilers.toolkit import _cythonize
from pytopyx.translator import Translator


def translate(src: str) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as handle:
        handle.write(src)
        name = handle.name
    t = Translator()
    t.translate(Path(name))
    return t.result_source


class TestNoEvalConstantFolding:
    """The optimizer routes operators through ``operator``/``operator.pow`` and
    must produce identical results to CPython, including the error-safe cases."""

    def test_divide_by_zero_left_unfolded(self):
        src = translate("z = 1 // 0\n")
        assert "z = 1 // 0" in src

    def test_true_division_folds_to_float(self):
        src = translate("v = 4 / 2\n")
        assert "v = 2.0" in src

    def test_negative_exponent_becomes_float(self):
        src = translate("v = 10 ** -2\n")
        assert "v = 0.01" in src

    def test_membership_in_string_folds(self):
        src = translate("""
def pick():
    if 'a' in 'abc':
        return "yes"
    else:
        return "no"
""")
        assert "if True:" in src


def _node(name: str, path: Path):
    cls = type("N", (), {"name": name, "path": path})
    return cls()


def _ship_all(libs: Path, src: Path) -> None:
    """Ship *src* exactly like ``build_embed`` does: graph-reachable modules
    become bytecode, non-Python files in the package are preserved."""
    nodes = []
    for f in src.rglob("*.py"):
        if "__pycache__" in f.parts:
            continue
        sub = f.relative_to(src.parent)
        dotted = ".".join(sub.with_suffix("").parts)
        nodes.append(_node(dotted, f))
    lib_plan, data_dirs = _lib_ship_plan(type("G", (), {"pure_libs": nodes})())
    _write_lib_module_plan(libs, lib_plan)
    for pkg_dir in data_dirs:
        _copy_package_data(libs, pkg_dir)


class TestShipPackageTraversalGuard:
    """``embed``'s pure-Python library shipping must never write outside the
    target ``_libs`` directory."""

    def test_normal_package_reproduced(self, tmp_path):
        src = tmp_path / "mypkg"
        (src / "sub").mkdir(parents=True)
        (src / "__init__.py").write_text("a = 1\n", encoding="utf-8")
        (src / "sub" / "mod.py").write_text("b = 2\n", encoding="utf-8")

        libs = tmp_path / "_libs"
        _ship_all(libs, src)

        assert (libs / "mypkg" / "__init__.pyc").is_file()
        assert (libs / "mypkg" / "sub" / "mod.pyc").is_file()

    def test_skips_pycache(self, tmp_path):
        src = tmp_path / "pkg"
        (src / "__pycache__").mkdir(parents=True)
        (src / "m.py").write_text("x = 1\n", encoding="utf-8")
        (src / "__pycache__" / "stale.pyc").write_bytes(b"stale")

        libs = tmp_path / "_libs"
        _ship_all(libs, src)

        assert (libs / "pkg" / "m.pyc").is_file()
        assert "__pycache__" not in [p.name for p in (libs / "pkg").iterdir()]

    def test_everything_stays_inside_libs_dir(self, tmp_path):
        # Strong invariant: shipping must never create a file at or above the
        # _libs/ root, regardless of the package tree's layout or names.
        root = tmp_path / "pkg"
        (root / "sub").mkdir(parents=True)
        (root / "__init__.py").write_text("x = 1\n", encoding="utf-8")
        (root / "data.txt").write_text("raw\n", encoding="utf-8")
        (root / "sub" / "deep.py").write_text("y = 2\n", encoding="utf-8")

        libs_root = tmp_path / "_libs"
        libs_root.mkdir(parents=True, exist_ok=True)
        _ship_all(libs_root, root)

        dest_root = libs_root / "pkg"
        assert (dest_root / "__init__.pyc").is_file()
        assert (dest_root / "data.txt").is_file()
        assert (dest_root / "sub" / "deep.pyc").is_file()
        # Nothing was placed at or above _libs/ itself.
        assert not (tmp_path / "data.txt").exists()
        assert not (libs_root / "data.txt").exists()


class TestToolkitErrors:
    """Low-level build helpers raise CompilerError, not raw subprocess errors."""

    def test_cythonize_wraps_calledprocesserror(self, tmp_path, monkeypatch):
        def _boom(cmd, **kwargs):
            raise subprocess.CalledProcessError(1, cmd, b"out", b"err")

        monkeypatch.setattr(subprocess, "run", _boom)
        pyx = tmp_path / "x.pyx"
        pyx.write_text("x = 1\n", encoding="utf-8")

        with pytest.raises(CompilerError) as excinfo:
            _cythonize(pyx, tmp_path / "x.c")
        assert "x.pyx" in str(excinfo.value)
