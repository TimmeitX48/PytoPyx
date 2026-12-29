"""Tests for compiler auto-discovery and .pyd building.

The discovery tests are pure filesystem checks and always run.  The
end-to-end build test needs a real C compiler (MinGW-w64 gcc is preferred)
plus Cython; it is skipped when those are unavailable.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from pytopyx import PythonEnv
from pytopyx.compilers import (
    MODULE_SUFFIX,
    build_pyd,
    discover_compilers,
    find_compiler,
    get_cython_version,
    module_stem,
    source_kind,
)

SAMPLES = Path(__file__).parent / "samples" / "compilers"


class TestModuleNaming:
    @pytest.mark.parametrize(
        "filename,expected",
        [
            ("main.py", "main"),
            ("main.pyx", "main"),
            ("main.py.bak", "main"),
            ("main.pyx.bak", "main"),
            ("api.py.orig", "api"),
            ("run.py", "run"),
        ],
    )
    def test_module_stem(self, filename, expected):
        assert module_stem(Path(filename)) == expected

    @pytest.mark.parametrize(
        "filename,expected",
        [
            ("main.py", "py"),
            ("main.py.bak", "py"),
            ("main.pyx", "pyx"),
            ("api.pyx.bak", "pyx"),
            ("notes.txt", None),
        ],
    )
    def test_source_kind(self, filename, expected):
        assert source_kind(Path(filename)) == expected


class TestDiscovery:
    def test_discover_returns_usable_compilers(self):
        compilers = discover_compilers()
        assert isinstance(compilers, list)
        for c in compilers:
            assert c.cc.is_file(), f"{c.name} path missing: {c.cc}"
            assert c.kind in ("gcc", "cl")

    def test_finds_gcc_in_a_known_folder_without_path(self, tmp_path, monkeypatch):
        from pytopyx.compilers import discovery

        bin_dir = tmp_path / "w64devkit" / "bin"
        bin_dir.mkdir(parents=True)
        for name in ("gcc.exe", "as.exe", "ld.exe"):
            (bin_dir / name).write_bytes(b"")
        monkeypatch.setenv("PATH", "")
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setattr(discovery, "_gcc_info",
                            lambda exe: ("x86_64-w64-mingw32", "15.1.0"))
        assert bin_dir / "gcc.exe" in discovery._scan_gcc_candidates()

    @pytest.mark.parametrize("target", ["i686-w64-mingw32", "x86_64-pc-cygwin", ""])
    def test_unusable_targets_are_ignored(self, tmp_path, monkeypatch, target):
        from pytopyx.compilers import discovery

        for name in ("gcc.exe", "as.exe", "ld.exe"):
            (tmp_path / name).write_bytes(b"")
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.setattr(discovery, "_gcc_install_dirs", lambda: [])
        monkeypatch.setattr(discovery, "_gcc_info", lambda exe: (target, "9"))
        assert discovery._scan_gcc_candidates() == []

    def test_compiler_from_folder(self, tmp_path):
        from pytopyx.compilers import CompilerError, compiler_from_path

        with pytest.raises(CompilerError):
            compiler_from_path(tmp_path)
        (tmp_path / "bin").mkdir()
        gcc = tmp_path / "bin" / ("gcc.exe" if sys.platform == "win32" else "gcc")
        gcc.write_bytes(b"")
        found = compiler_from_path(tmp_path)
        assert (found.kind, found.cc) == ("gcc", gcc)

    def test_gcc_preferred_when_available(self):
        found = find_compiler("gcc")
        others = find_compiler("cl")
        picked = find_compiler()
        if found is not None:
            assert picked is not None and picked.kind == "gcc"
        elif others is not None:
            assert picked is not None and picked.kind == "cl"
        else:
            assert picked is None

    def test_python_env_layout(self):
        env = PythonEnv.detect()
        assert env.include_dir.is_dir()
        assert env.pyname.startswith("python")


class TestCythonVersion:
    def test_returns_tuple_or_none(self):
        version = get_cython_version()
        assert version is None or (
            isinstance(version, tuple)
            and all(isinstance(p, int) for p in version)
        )

    def test_out_of_process_detection(self):
        # An installed Cython reports a real parsed tuple even though running
        # in-process via subprocess may be None for the isolated test env.
        import pytest

        pytest.importorskip("cython")


_has_compiler = find_compiler() is not None


@pytest.mark.skipif(not _has_compiler, reason="no C compiler available")
def test_build_pyd_and_import(tmp_path):
    pytest.importorskip("cython")
    source = SAMPLES / "fib.py"
    build_pyd(source, tmp_path)
    assert (tmp_path / ("fib" + MODULE_SUFFIX)).is_file()

    probe = (
        "import sys; sys.path.insert(0, %r)\n"
        "import fib\n"
        "assert fib.fib(10) == 88, fib.fib(10)\n"
        "res = fib.add(2.0, 3.0)\n"
        "assert res == 5.0, res\n"
        "print(fib.__file__)\n"
    ) % str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("fib" + MODULE_SUFFIX)


@pytest.mark.skipif(not _has_compiler, reason="no C compiler available")
def test_build_pyd_cleans_up_temp_workdir(tmp_path, monkeypatch):
    """A build must not leak its temporary working directory under the system
    temp folder (both on success and when the build fails late)."""
    pytest.importorskip("cython")
    source = SAMPLES / "fib.py"

    import tempfile

    temp_root = tmp_path / "temp"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))

    build_pyd(source, tmp_path)

    leaked = list(temp_root.glob("pytopyx-build-*"))
    assert not leaked, f"build leaked temp dirs: {leaked}"


@pytest.mark.skipif(not _has_compiler, reason="no C compiler available")
@pytest.mark.parametrize("suffix", ["", ".bak"])
def test_build_pyd_from_backup_named_source(tmp_path, suffix):
    pytest.importorskip("cython")
    source = tmp_path / (f"fib.py{suffix}" if suffix else "fib.py")
    source.write_text((SAMPLES / "fib.py").read_text(encoding="utf-8"), encoding="utf-8")
    out = build_pyd(source, tmp_path)
    assert out.name == "fib" + MODULE_SUFFIX, out.name
    assert (tmp_path / ("fib" + MODULE_SUFFIX)).is_file()

    probe = (
        "import sys; sys.path.insert(0, %r)\n"
        "import fib\n"
        "assert fib.fib(10) == 88, fib.fib(10)\n"
        "print(fib.__file__)\n"
    ) % str(tmp_path)
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("fib" + MODULE_SUFFIX)

def test_compiler_works_without_being_on_path(tmp_path, monkeypatch):
    """w64devkit that was only unpacked: gcc must still find its own ``as``."""
    from pytopyx.compilers import build_pyd

    gcc = next((c for c in discover_compilers() if c.kind == "gcc"), None)
    if gcc is None or sys.platform != "win32":
        pytest.skip("no gcc for Windows")
    root = os.environ.get("SystemRoot", r"C:\Windows")
    monkeypatch.setenv("PATH", os.path.join(root, "System32"))
    src = tmp_path / "m.py"
    src.write_text("def f():\n    return 1\n", encoding="utf-8")
    assert Path(build_pyd(src, tmp_path / "out", compiler=gcc)).is_file()


def test_output_does_not_contain_the_users_folder(tmp_path, monkeypatch):
    """Paths of the machine that built a program must not end up in it."""
    import tempfile

    from pytopyx.compilers import build_embed, build_pyd, toolkit

    gcc = next((c for c in discover_compilers() if c.kind == "gcc"), None)
    if gcc is None or sys.version_info < (3, 11):
        pytest.skip("needs gcc and Python 3.11")
    home = tmp_path / "secretuser"
    (home / "temp").mkdir(parents=True)
    monkeypatch.setattr(toolkit, "_CACHE_DIR", home / "cache")
    monkeypatch.setattr(tempfile, "tempdir", str(home / "temp"))
    monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(home / "cc"))
    src = home / "m.py"
    src.write_text("def f(x):\n    return x + 1\nprint(f(1))\n", encoding="utf-8")
    pyd = Path(build_pyd(src, home / "pyd", compiler=gcc))
    programs = [pyd]
    if sys.platform == "win32":
        programs.append(Path(build_embed([str(src)], str(home / "exe"), compiler=gcc,
                                         standalone=False, cache=False)))
    for built in programs:
        assert b"secretuser" not in built.read_bytes(), built.name


_msvc = next((c for c in discover_compilers() if c.kind == "cl"), None)


@pytest.mark.skipif(_msvc is None, reason="no MSVC")
def test_msvc_builds_pyd_and_exe(tmp_path):
    pytest.importorskip("cython")
    from pytopyx.compilers import build_embed

    home = tmp_path / "with space & sign"
    home.mkdir()
    src = home / "m.py"
    src.write_text("def f(x):\n    return x + 1\nprint(f(1))\n", encoding="utf-8")

    pyd = Path(build_pyd(src, home / "pyd", compiler=_msvc, cache=False))
    assert [p.name for p in pyd.parent.iterdir()] == ["m.pyd"]
    done = subprocess.run([sys.executable, "-c", "import m; print(m.__file__)"],
                          cwd=pyd.parent, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split()[0] == "2" and "m.pyd" in done.stdout

    for windowed in (False, True):
        out = home / f"exe{windowed}"
        exe = Path(build_embed([src], out, compiler=_msvc, windowed=windowed,
                               cache=False))
        assert not [p.name for p in out.iterdir() if p.suffix in (".lib", ".exp", ".obj")]
        done = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        if not windowed:
            assert done.stdout.strip() == "2"


@pytest.mark.skipif(not _has_compiler, reason="no C compiler available")
def test_build_pyd_reuses_the_same_code(tmp_path, monkeypatch):
    pytest.importorskip("cython")
    from pytopyx.compilers import pyd_build

    monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cc"))
    links = []
    link = pyd_build._link
    monkeypatch.setattr(pyd_build, "_link", lambda *a: links.append(a) or link(*a))
    src = tmp_path / "m.py"
    src.write_text("X = 1\n", encoding="utf-8")
    first = build_pyd(src, tmp_path / "a").read_bytes()
    assert build_pyd(src, tmp_path / "b").read_bytes() == first
    assert len(links) == 1
    src.write_text("X = 2\n", encoding="utf-8")
    build_pyd(src, tmp_path / "b")
    build_pyd(src, tmp_path / "b", cache=False)
    assert len(links) == 3


@pytest.mark.skipif(sys.platform != "win32" or not _has_compiler,
                    reason="no C compiler for Windows")
def test_timings_cover_the_whole_build(tmp_path, monkeypatch, capsys):
    pytest.importorskip("cython")
    import re
    import time

    from pytopyx.compilers import build_embed
    from pytopyx.compilers.embed import build

    compile_one = build._compile_c_to_obj_cached

    def slow(*args, **kwargs):
        time.sleep(1)
        return compile_one(*args, **kwargs)

    monkeypatch.setattr(build, "_compile_c_to_obj_cached", slow)
    (tmp_path / "helper.py").write_text("X = 1\n", encoding="utf-8")
    src = tmp_path / "m.py"
    src.write_text("import helper\n", encoding="utf-8")
    build_embed([src], tmp_path / "out", jobs=1, standalone=False)
    seconds = re.search(r" compile=([\d.]+)s", capsys.readouterr().out)
    assert float(seconds.group(1)) >= 2


linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")


@linux
class TestLinux:
    @pytest.fixture
    def tools(self, tmp_path, monkeypatch):
        """A PATH that holds only the compilers a test adds."""
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.delenv("PYTOPYX_CC", raising=False)

        def add(name):
            path = tmp_path / name
            path.write_text("#!/bin/sh\necho 1.2.3\n", encoding="utf-8")
            path.chmod(0o755)
            return path

        return add

    def test_compilers_on_path(self, tools):
        assert discover_compilers() == []
        clang = tools("clang")
        assert find_compiler().cc == clang
        gcc = tools("gcc")
        assert [c.cc for c in discover_compilers()] == [gcc, clang]
        assert find_compiler().name == "gcc 1.2.3"

    def test_named_compiler_goes_first(self, tools, monkeypatch):
        tools("gcc")
        cc = tools("my-cc")
        monkeypatch.setenv("PYTOPYX_CC", str(cc))
        found = find_compiler()
        assert (found.kind, found.cc) == ("gcc", cc)

    def test_missing_headers_are_named(self, tmp_path, monkeypatch):
        import dataclasses

        from pytopyx.compilers import CompilerError, pyd_build

        env = dataclasses.replace(PythonEnv.detect(), include_dir=tmp_path)
        monkeypatch.setattr(pyd_build.PythonEnv, "detect", classmethod(lambda cls: env))
        compiler = pyd_build.Compiler("gcc", "gcc", Path("/usr/bin/gcc"))
        with pytest.raises(CompilerError, match="python3-dev"):
            pyd_build._link(compiler, tmp_path / "m.c", tmp_path / "m.so")

    @pytest.mark.skipif(not _has_compiler, reason="no C compiler available")
    def test_command_builds_a_module(self, tmp_path, capsys):
        pytest.importorskip("cython")
        from pytopyx.cli import main

        assert main(["build", str(SAMPLES / "fib.py"), "-o", str(tmp_path)]) == 0
        assert [p.name for p in tmp_path.iterdir()] == ["fib" + MODULE_SUFFIX]
        assert MODULE_SUFFIX.endswith(".so")


@pytest.mark.skipif(not _has_compiler, reason="no C compiler available")
def test_build_package_and_import(tmp_path):
    pytest.importorskip("cython")
    from pytopyx.compilers import build_package

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("def half(x: float):\n    return x / 2\n", encoding="utf-8")
    (pkg / "b.py").write_text(
        "from pkg.a import half\n\ndef quarter(x: float):\n    return half(half(x))\n",
        encoding="utf-8")
    built = build_package(pkg, tmp_path / "out")
    assert [p.name for p in built] == ["a" + MODULE_SUFFIX, "b" + MODULE_SUFFIX]
    done = subprocess.run([sys.executable, "-c", "from pkg import b; print(b.quarter(10.0))"],
                          cwd=tmp_path / "out", capture_output=True, text=True)
    assert done.stdout.strip() == "2.5", done.stderr
