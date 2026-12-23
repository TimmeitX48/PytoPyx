"""Tests for the backend seam (PyO3-ready architecture hook)."""

from __future__ import annotations

import ast

import pytest

from pytopyx.backends import (
    CythonBackend,
    RustPyO3Backend,
    make_backend,
)
from pytopyx.inferencer import TypeInferencer


def test_cython_backend_emits_source():
    tree = ast.parse("x = 42")
    ti = TypeInferencer()
    ti.infer(tree)
    backend = CythonBackend(ti)
    out = backend.generate(tree, [])
    assert "x = 42" in out.splitlines()


def test_make_backend_factory():
    ti = TypeInferencer()
    assert isinstance(make_backend("cython", ti), CythonBackend)
    assert isinstance(make_backend("rust", ti), RustPyO3Backend)
    with pytest.raises(ValueError):
        make_backend("nope", ti)


def test_make_backend_rust_aliases():
    ti = TypeInferencer()
    for alias in ("rust", "pyo3", "rust-pyO3"):
        assert isinstance(make_backend(alias, ti), RustPyO3Backend)


def test_make_backend_alias_defaults_independent():
    ti = TypeInferencer()
    # each call returns a fresh instance; inferencer not shared incorrectly
    a = make_backend("pyo3", ti)
    b = make_backend("rust-pyO3", ti)
    assert isinstance(a, RustPyO3Backend) and isinstance(b, RustPyO3Backend)
    assert a is not b


def test_rust_backend_emits_module():
    ti = TypeInferencer()
    tree = ast.parse("def f(x: int) -> int:\n    return x * 2")
    ti.infer(tree)
    backend = RustPyO3Backend(ti, module_name="demo")
    out = backend.generate(tree, [])
    assert "fn demo(m: &Bound<'_, PyModule>)" in out
    assert "wrap_pyfunction!" in out
    assert not backend.need_slow


def test_translator_accepts_backend_name():
    from pytopyx.translator import Translator

    t = Translator(backend="cython")
    assert t.backend == "cython"
