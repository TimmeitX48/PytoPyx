"""Tests for the cached Cython/compiler wrappers in
``pytopyx.compilers.embed.cc``.

The cache key covers every input of the step, so a second call with identical
inputs must NOT re-invoke Cython / the C compiler -- only copy the cached
artifact back.  Wrong (partial) keys would make these tests fail hard by
raising in the mocked producer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pytopyx.compilers.discovery import Compiler, PythonEnv
from pytopyx.compilers.embed import cc
from pytopyx.compilers.embed.cc import (
    _compile_c_to_obj_cached,
    _cython_embed_cached,
    _cythonize_cached,
)


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))
    return tmp_path / "cc"


def _fake_cythonize(calls):
    def _fake(pyx, c_file, include_dirs=(), module_name=None):
        calls.append(pyx.name)
        leaf = (module_name or pyx.stem).rsplit(".", 1)[-1]
        c_file.write_text(
            f"/* cythonized {pyx.name} */\nPyInit_{leaf}(void){{return 0;}}\n",
            encoding="utf-8",
        )
    return _fake


def _fake_embed(calls):
    def _fake(modules, embed_into, pyx_file, output_c, include_dirs=()):
        calls.append(embed_into)
        output_c.write_text(f"/* embed {embed_into} */", encoding="utf-8")
    return _fake


def _fake_compile(calls):
    def _fake(compiler, c_file, obj_file, py, include_dirs=()):
        calls.append(c_file.name)
        obj_file.write_bytes(b"obj")
    return _fake


def test_cythonize_cached_hit_skips_subprocess(tmp_path, cache_dir, monkeypatch):
    pyx = tmp_path / "m.pyx"
    pyx.write_text("cdef int x = 1", encoding="utf-8")
    out1 = tmp_path / "m1.c"
    out2 = tmp_path / "m2.c"

    calls: list = []
    monkeypatch.setattr(cc, "_cythonize", _fake_cythonize(calls))

    _cythonize_cached(pyx, out1, "m", (3, 0, 0), cache=True)
    _cythonize_cached(pyx, out2, "m", (3, 0, 0), cache=True)

    assert calls == ["m.pyx"], "second call must reuse the cache"
    assert out2.read_text(encoding="utf-8").startswith("/* cythonized")
    # both outputs carry the flat PyInit symbol the cache stored.
    assert "PyInit" in out1.read_text(encoding="utf-8")
    assert "PyInit" in out2.read_text(encoding="utf-8")


def test_cythonize_cached_key_differs_by_module(tmp_path, cache_dir, monkeypatch):
    pyx = tmp_path / "m.pyx"
    pyx.write_text("cdef int x = 1", encoding="utf-8")

    calls: list = []
    monkeypatch.setattr(cc, "_cythonize", _fake_cythonize(calls))

    a = tmp_path / "a.c"
    b = tmp_path / "b.c"
    _cythonize_cached(pyx, a, "pkg.mod", (3, 0, 0), cache=True)
    _cythonize_cached(pyx, b, "pkg.other", (3, 0, 0), cache=True)
    assert calls == ["m.pyx", "m.pyx"]


def test_cythonize_cached_key_differs_by_pyx(tmp_path, cache_dir, monkeypatch):
    a = tmp_path / "a.pyx"
    a.write_text("cdef int x = 1", encoding="utf-8")
    b = tmp_path / "b.pyx"
    b.write_text("cdef int x = 2", encoding="utf-8")

    calls: list = []
    monkeypatch.setattr(cc, "_cythonize", _fake_cythonize(calls))

    _cythonize_cached(a, tmp_path / "o1.c", "m", (3, 0, 0), cache=True)
    _cythonize_cached(b, tmp_path / "o2.c", "m", (3, 0, 0), cache=True)
    assert calls == ["a.pyx", "b.pyx"]


def test_cythonize_cached_no_cache_always_runs(tmp_path, cache_dir, monkeypatch):
    pyx = tmp_path / "m.pyx"
    pyx.write_text("cdef int x = 1", encoding="utf-8")
    calls: list = []
    monkeypatch.setattr(cc, "_cythonize", _fake_cythonize(calls))
    out = tmp_path / "m.c"
    _cythonize_cached(pyx, out, "m", (3, 0, 0), cache=False)
    _cythonize_cached(pyx, out, "m", (3, 0, 0), cache=False)
    assert calls == ["m.pyx", "m.pyx"]


def test_embed_cached_hit_skips_subprocess(tmp_path, cache_dir, monkeypatch):
    pyx = tmp_path / "main.pyx"
    pyx.write_text("cdef int y = 2", encoding="utf-8")
    calls: list = []
    monkeypatch.setattr(cc, "_cython_embed_modules", _fake_embed(calls))

    o1 = tmp_path / "main1.c"
    o2 = tmp_path / "main2.c"
    modules = ["main", "a", "b"]
    _cython_embed_cached(modules, "main", pyx, o1, (3, 0, 0), cache=True)
    _cython_embed_cached(modules, "main", pyx, o2, (3, 0, 0), cache=True)
    assert calls == ["main"]
    assert o2.read_text(encoding="utf-8").startswith("/* embed")


def test_embed_cached_key_differs_by_module_set(tmp_path, cache_dir, monkeypatch):
    pyx = tmp_path / "main.pyx"
    pyx.write_text("cdef int y = 2", encoding="utf-8")
    calls: list = []
    monkeypatch.setattr(cc, "_cython_embed_modules", _fake_embed(calls))

    o1 = tmp_path / "m1.c"
    o2 = tmp_path / "m2.c"
    _cython_embed_cached(["main", "a"], "main", pyx, o1, (3, 0, 0), cache=True)
    _cython_embed_cached(["main", "a", "b"], "main", pyx, o2, (3, 0, 0), cache=True)
    assert calls == ["main", "main"]


def test_compile_cached_hit_skips_subprocess(tmp_path, cache_dir, monkeypatch):
    c_file = tmp_path / "m.c"
    c_file.write_text("int main(void){return 0;}", encoding="utf-8")
    gcc = Compiler("gcc", "gcc", Path("gcc.exe"))
    py = PythonEnv(base=tmp_path, include_dir=tmp_path, libs_dir=tmp_path,
                   dll=None, pyname="python312")

    calls: list = []
    monkeypatch.setattr(cc, "_compile_c_to_obj", _fake_compile(calls))

    o1 = tmp_path / "m1.o"
    o2 = tmp_path / "m2.o"
    _compile_c_to_obj_cached(gcc, c_file, o1, py, cache=True)
    _compile_c_to_obj_cached(gcc, c_file, o2, py, cache=True)
    assert calls == ["m.c"]
    assert o2.read_bytes() == b"obj"
    # a compiler switch invalidates the cached .o
    cl = Compiler("cl", "cl", Path("cl.exe"))
    o3 = tmp_path / "m3.o"
    _compile_c_to_obj_cached(cl, c_file, o3, py, cache=True)
    assert calls == ["m.c", "m.c"]