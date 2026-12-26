"""Unit tests for the auto-collection integration in ``build_embed``.

These avoid a real C compiler/cython by monkeypatching compiler detection;
the auto-collection error path runs before any C compilation occurs.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

import pytopyx.compilers.discovery as _discovery
import pytopyx.compilers.embed_build as _embed_build
from pytopyx.compilers import Compiler, CompilerError, build_embed

_FAKE = Compiler("gcc", "fake gcc", Path("gcc"))


@pytest.fixture(autouse=True)
def _no_real_build(monkeypatch):
    """Make build_embed think a compiler + Cython >= 3 are available so it
    passes method resolution and reaches the auto-collection phase."""
    monkeypatch.setattr(_discovery, "find_compiler", lambda *a, **k: _FAKE)
    monkeypatch.setattr(_discovery, "get_cython_version", lambda: (3, 1, 0))
    monkeypatch.setattr(_embed_build, "find_compiler", lambda *a, **k: _FAKE)
    monkeypatch.setattr(_embed_build, "get_cython_version", lambda: (3, 1, 0))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_auto_unresolved_import_raises_and_logs(tmp_path):
    """An unresolvable import stops the build with a CompilerError and writes
    a .log listing the failure when ``log`` is requested."""
    log = tmp_path / "auto-collect.log"
    (tmp_path / "app.py").write_text(
        "import definitely_missing_module\nx = 1\n", encoding="utf-8"
    )
    with pytest.raises(CompilerError) as excinfo:
        build_embed(
            [tmp_path / "app.py"],
            out_dir=tmp_path / "d",
            log=log,
        )
    assert "definitely_missing_module" in str(excinfo.value)
    assert log.is_file()
    assert "definitely_missing_module" in log.read_text(encoding="utf-8")


def test_auto_cycle_not_reported_as_unresolved(tmp_path):
    """A cyclic local import is collected as local (both files present), so
    it is *not* an unresolvable-import error."""
    (tmp_path / "cycle_a.py").write_text("import cycle_b\n", encoding="utf-8")
    (tmp_path / "cycle_b.py").write_text("import cycle_a\n", encoding="utf-8")
    # build_embed would try to compile; we only need the graph decision, which
    # is exercised to the point that no unresolvable error is raised.
    from pytopyx.depgraph import DependencyGraph

    g = DependencyGraph(project_dirs=[tmp_path]).collect(
        [tmp_path / "cycle_a.py"]
    )
    assert not g.errors
    names = {n.name for n in g.locals}
    assert {"cycle_a", "cycle_b"} <= names


def test_main_module_accepts_path_and_module_name(tmp_path):
    """``--main`` accepts both a dotted module name and the path of a project
    source; the GUI renders paths in its final build command line."""
    from pytopyx.compilers.embed_build import _resolve_main_module

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "run.py").write_text("print('hi')\n", encoding="utf-8")
    (proj / "src").mkdir()
    (proj / "src" / "main.py").write_text("print('main')\n", encoding="utf-8")
    embed_files = {
        "run": proj / "run.py",
        "src.main": proj / "src" / "main.py",
    }
    sources = [proj / "run.py", proj / "src" / "main.py"]
    assert _resolve_main_module("run", sources, embed_files) == "run"
    assert (
        _resolve_main_module(str(proj / "run.py"), sources, embed_files)
        == "run"
    )
    assert (
        _resolve_main_module(
            str(proj / "src" / "main.py"), sources, embed_files
        )
        == "src.main"
    )
    assert _resolve_main_module("nonexistent", sources, embed_files) == "nonexistent"
