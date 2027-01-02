"""Unit tests for the persistent cross-run embed caches (translation output
and auto-collection graph snapshot) in ``compilers.embed.cache``.

The caches are keyed by file *contents*, so a warm build skips the AST passes
and the dependency walk entirely.  These tests verify the roundtrip and the
invalidation rules without invoking Cython / a C compiler.
"""

from __future__ import annotations

import ast
import sys
import types
from pathlib import Path

import pytest

from pytopyx.compilers.embed import cache
from pytopyx.depgraph import DependencyGraph


@pytest.fixture(autouse=True)
def _isolated_ccache(monkeypatch, tmp_path):
    """Point the persistent cache at a throwaway dir so tests never touch the
    real %LOCALAPPDATA%\\pytopyx\\cc and never pollute it."""
    monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))


def _src(tmp_path, text: str, name: str = "app"):
    p = tmp_path / f"{name}.py"
    p.write_text(text, encoding="utf-8")
    return p


# --- translate cache -------------------------------------------------------


def test_translate_cached_roundtrip(tmp_path):
    src = _src(tmp_path, "x = 1\ndef f(a):\n    return a + x\n")
    assert cache.translate_cached(src, "app", "", False) is None
    cache.translate_store(src, "app", "", False, "cdef int x = 1\n", {"pkg.x": "cdef int y"})
    got = cache.translate_cached(src, "app", "", False)
    assert got == ("cdef int x = 1\n", {"pkg.x": "cdef int y"})


def test_translate_cache_invalidated_on_source_change(tmp_path):
    src = _src(tmp_path, "x = 1\n")
    cache.translate_store(src, "app", "", False, "cdef int x = 1\n", {})
    assert cache.translate_cached(src, "app", "", False) is not None
    src.write_text("x = 2\n", encoding="utf-8")
    assert cache.translate_cached(src, "app", "", False) is None


def test_translate_cache_keyed_by_module_and_main_flag(tmp_path):
    src = _src(tmp_path, "x = 1\n")
    cache.translate_store(src, "app", "", False, "cdef int x = 1\n", {})
    # different module name -> miss
    assert cache.translate_cached(src, "other", "", False) is None
    # same module but main-module translation requested -> miss
    assert cache.translate_cached(src, "app", "", True) is None


def test_translate_cache_keyed_by_vroot(tmp_path):
    src = _src(tmp_path, "x = 1\n")
    cache.translate_store(src, "pkg.mod", "/_vroot/pkg", False, "cdef int x = 1\n", {})
    # different asset-vroot (different namespace) -> miss
    assert cache.translate_cached(src, "pkg.mod", "/_vroot/other", False) is None


# --- graph snapshot --------------------------------------------------------


def _small_project(tmp_path):
    pkg = tmp_path / "proj"
    pkg.mkdir()
    (pkg / "main.py").write_text("from mod import f\nprint(f())\n", encoding="utf-8")
    (pkg / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    return pkg / "main.py"


def test_graph_snapshot_roundtrip(tmp_path):
    entry = _small_project(tmp_path)
    graph = DependencyGraph(project_dirs=[tmp_path / "proj"]).collect([entry])
    assert not graph.errors
    info = cache.graph_to_info(graph)
    assert {"main", "mod"} <= set(info["embed"])
    assert all(isinstance(p, Path) for p in info["embed"].values())
    cache.graph_store([entry], [tmp_path / "proj"], (), (), info)
    reused = cache.graph_cached([entry], [tmp_path / "proj"], (), ())
    assert reused is not None
    assert reused["embed"] == info["embed"]
    assert reused["lib_plan"] == info["lib_plan"]
    assert reused["data_dirs"] == info["data_dirs"]
    assert reused["log_lines"] == info["log_lines"]


def test_graph_snapshot_invalidated_on_source_change(tmp_path):
    entry = _small_project(tmp_path)
    graph = DependencyGraph(project_dirs=[tmp_path / "proj"]).collect([entry])
    info = cache.graph_to_info(graph)
    cache.graph_store([entry], [tmp_path / "proj"], (), (), info)
    assert cache.graph_cached([entry], [tmp_path / "proj"], (), ()) is not None
    (tmp_path / "proj" / "mod.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    assert cache.graph_cached([entry], [tmp_path / "proj"], (), ()) is None


def test_graph_snapshot_invalidated_on_data_dir_change(tmp_path):
    entry = _small_project(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    (data / "a.txt").write_text("a", encoding="utf-8")
    info = {
        "embed": {},
        "lib_plan": [],
        "data_dirs": [data],
        "ext_libs": [],
        "created_inits": [],
        "log_lines": [],
    }
    cache.graph_store([entry], [tmp_path / "proj"], (), (), info)
    assert cache.graph_cached([entry], [tmp_path / "proj"], (), ()) is not None
    # a new file inside the shipped data dir invalidates the snapshot
    (data / "b.txt").write_text("b", encoding="utf-8")
    assert cache.graph_cached([entry], [tmp_path / "proj"], (), ()) is None


def test_graph_snapshot_keyed_by_search_dirs(tmp_path):
    entry = _small_project(tmp_path)
    graph = DependencyGraph(project_dirs=[tmp_path / "proj"]).collect([entry])
    info = cache.graph_to_info(graph)
    cache.graph_store([entry], [tmp_path / "proj"], ("/vendored",), (), info)
    # different sys_dirs (e.g. changed PYTHONPATH) -> miss
    assert cache.graph_cached([entry], [tmp_path / "proj"], ("/elsewhere",), ()) is None


# --- impl digest -----------------------------------------------------------


def test_impl_digest_available_in_repo(monkeypatch):
    assert isinstance(cache.translate_impl_digest(), str)
    assert isinstance(cache.graph_impl_digest(), str)
    # deterministic for the same source tree
    assert cache.translate_impl_digest() == cache.translate_impl_digest()


# --- baked implementation hashes (packaged GUI/CLI builds) -----------------


def test_code_hashes_generate_matches_live(tmp_path):
    target = tmp_path / "_code_hashes.py"
    mod = cache.write_code_hashes(target)
    ns: dict = {}
    exec(mod.read_text(encoding="utf-8"), ns)  # noqa: S102 - test-only eval
    assert ns["_TRANSLATE_IMPL_SHA"] == cache.translate_impl_digest()
    assert ns["_GRAPH_IMPL_SHA"] == cache.graph_impl_digest()


def test_baked_impl_digest_fallback_when_sources_unreadable(tmp_path, monkeypatch):
    # simulate an embedded build: the real implementation .py files are not on
    # disk, but the digests frozen into pytopyx._code_hashes stand in for them.
    empty = tmp_path / "nope"
    empty.mkdir()
    monkeypatch.setattr(cache, "_pkg_root", lambda: empty)
    monkeypatch.setattr(
        cache,
        "_baked_code_hashes",
        types.SimpleNamespace(
            _TRANSLATE_IMPL_SHA="a" * 32, _GRAPH_IMPL_SHA="b" * 32
        ),
    )
    assert cache.translate_impl_digest() == "a" * 32
    assert cache.graph_impl_digest() == "b" * 32
    # the persistent caches work off the baked digest
    src = _src(tmp_path, "x = 1\n")
    cache.translate_store(src, "app", "", False, "cdef int x = 1\n", {})
    assert cache.translate_cached(src, "app", "", False) == ("cdef int x = 1\n", {})


def test_baked_impl_digest_none_without_baked_module(tmp_path, monkeypatch):
    empty = tmp_path / "nope"
    empty.mkdir()
    monkeypatch.setattr(cache, "_pkg_root", lambda: empty)
    monkeypatch.setattr(cache, "_baked_code_hashes", None)
    assert cache.translate_impl_digest() is None
    assert cache.graph_impl_digest() is None


# --- shipped-library bytecode cache (libs._compile_one_lib) ----------------


def test_pyc_cache_roundtrip(tmp_path):
    from pytopyx.compilers.embed import libs

    src = _src(tmp_path, "VALUE = 41\n", name="mod")
    dest = tmp_path / "out" / "mod.pyc"
    libs._compile_one_lib(dest, src)
    assert dest.is_file()
    first = dest.read_bytes()
    dest.unlink()
    # warm rebuild reproduces the exact bytecode without recompiling
    libs._compile_one_lib(dest, src)
    assert dest.read_bytes() == first
    # changing the source produces a new .pyc
    src.write_text("VALUE = 42\n", encoding="utf-8")
    dest.unlink()
    libs._compile_one_lib(dest, src)
    assert dest.read_bytes() != first


def test_pyc_does_not_record_build_machine_paths(tmp_path):
    from pytopyx.compilers.embed import libs

    src = _src(tmp_path, "def f():\n    return 1\n", name="mod")
    libs_dir = tmp_path / "out"
    libs._write_lib_module_plan(libs_dir, [(Path("pkg/mod.py"), src)])
    data = (libs_dir / "pkg" / "mod.pyc").read_bytes()
    assert str(tmp_path).encode() not in data
    assert b"pkg/mod.py" in data


# --- executable link cache (cc._link_embed_cached) -------------------------


def test_link_cache_roundtrip(tmp_path, monkeypatch):
    from pytopyx.compilers.embed import cc as cc
    from pytopyx.compilers.discovery import Compiler, PythonEnv

    main_c = tmp_path / "main.c"
    main_c.write_text("int main(void) { return 0; }\n", encoding="utf-8")
    obj1 = tmp_path / "a.o"
    obj1.write_bytes(b"OBJECT-A")
    obj2 = tmp_path / "b.o"
    obj2.write_bytes(b"OBJECT-B")
    out = tmp_path / "app.exe"

    compiler = Compiler(kind="fake", name="fake", cc=Path(sys.executable))
    py = PythonEnv(
        base=tmp_path,
        include_dir=tmp_path / "inc",
        libs_dir=tmp_path / "libs",
        dll=None,
        pyname="python312",
    )
    calls: list = []

    def fake_link(compiler_, objects_, out_exe_, py_, windowed=False):
        calls.append(tuple(str(o) for o in objects_))
        out_exe_.write_bytes(b"EXE-V1")

    monkeypatch.setattr(cc, "_link_embed", fake_link)

    cc._link_embed_cached(compiler, main_c, [obj2, obj1], out, py)
    assert calls == [(str(obj2), str(obj1))]
    assert out.read_bytes() == b"EXE-V1"

    # same inputs -> cached exe copied back without re-linking
    out.unlink()
    cc._link_embed_cached(compiler, main_c, [obj1, obj2], out, py)
    assert calls == [(str(obj2), str(obj1))]
    assert out.read_bytes() == b"EXE-V1"

    # different link flavor (windowed subsystem) -> re-link
    out.unlink()
    cc._link_embed_cached(compiler, main_c, [obj1, obj2], out, py, windowed=True)
    assert len(calls) == 2

    # changed object file -> re-link
    obj1.write_bytes(b"OBJECT-A-V2")
    out.unlink()
    cc._link_embed_cached(compiler, main_c, [obj1, obj2], out, py)
    assert len(calls) == 3


def test_every_module_of_the_translator_is_in_the_key():
    root = cache._pkg_root()
    found, todo = set(), ["translator.py"]
    while todo:
        name = todo.pop()
        if name in found:
            continue
        found.add(name)
        for node in ast.walk(ast.parse((root / name).read_bytes())):
            if isinstance(node, ast.ImportFrom) and node.level:
                folder = (root / name).parents[node.level - 1]
                base = folder.joinpath(*(node.module or "").split("."))
                files = [base.with_suffix(".py")] if node.module else []
                files += [base / f"{a.name}.py" for a in node.names]
                todo += [f.relative_to(root).as_posix() for f in files if f.is_file()]
    found.remove("rustgen.py")  # not used by embed
    assert found <= set(cache._TRANSLATE_IMPL)
