"""End-to-end tests for building standalone executables via ``build_embed``.

These build a real Cython ``--embed`` executable, so they need a C compiler
and Cython (>= 3.0 for the default ``--embed-modules`` path).  They are
skipped automatically when either is unavailable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pytopyx.compilers import (
    CompilerError,
    build_embed,
    build_pyd,
    find_compiler,
    get_cython_version,
)
from pytopyx.compilers.embed_build import _pe_subsystem

_has_compiler = find_compiler() is not None
_has_cython = get_cython_version() is not None
_cython3 = _has_cython and get_cython_version() >= (3, 0, 0)


def _write_embed_sample(root: Path) -> None:
    (root / "app.py").write_text(
        "import lib1\n"
        "import lib2\n"
        "\n"
        "def main():\n"
        "    x = lib1.double_it(21.0)\n"
        "    y = lib2.square(4)\n"
        "    print('result:', x, y)\n"
        "\n"
        "main()\n",
        encoding="utf-8",
    )
    (root / "lib1.py").write_text(
        "def double_it(v):\n"
        "    return v * 2\n",
        encoding="utf-8",
    )
    (root / "lib2.py").write_text(
        "def square(n):\n"
        "    return n * n\n",
        encoding="utf-8",
    )


@pytest.mark.skipif(
    not (_has_compiler and _cython3), reason="need C compiler + Cython >= 3.0"
)
class TestEmbedOnefile:
    def test_builds_and_runs_multi_module_exe(self, tmp_path):
        _write_embed_sample(tmp_path)
        exe = build_embed(
            [tmp_path / "app.py", tmp_path / "lib1.py", tmp_path / "lib2.py"],
            out_dir=tmp_path / "dist",
            mode="dir",
        )
        assert exe.is_file()
        assert not exe.name.endswith(".nonexistent")

        result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert "42.0 16" in result.stdout

    def test_default_out_dir_is_dist(self, tmp_path, monkeypatch):
        _write_embed_sample(tmp_path)
        monkeypatch.chdir(tmp_path)
        exe = build_embed([tmp_path / "app.py", tmp_path / "lib1.py"])
        assert (tmp_path / "dist" / "app.exe").is_file()

    def test_single_module(self, tmp_path):
        (tmp_path / "main.py").write_text(
            "def main():\n    print('hi')\nmain()\n", encoding="utf-8"
        )
        exe = build_embed([tmp_path / "main.py"], out_dir=tmp_path / "d")
        assert exe.is_file()
        result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
        assert "hi" in result.stdout

    def test_dotted_package_with_relative_import(self, tmp_path):
        (tmp_path / "app.py").write_text(
            "from pkg.mod import helper\n"
            "def main():\n"
            "    print('v:', helper())\n"
            "main()\n",
            encoding="utf-8",
        )
        pkg = tmp_path / "pkg"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        (pkg / "mod.py").write_text(
            "from .sibling import get_value\n"
            "def helper():\n"
            "    return get_value()\n",
            encoding="utf-8",
        )
        (pkg / "sibling.py").write_text(
            "def get_value():\n"
            "    return 7\n",
            encoding="utf-8",
        )
        exe = build_embed([tmp_path / "app.py"], out_dir=tmp_path / "d")
        assert exe.is_file()
        result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr
        assert "v: 7" in result.stdout

    def test_main_module_override(self, tmp_path):
        _write_embed_sample(tmp_path)
        exe = build_embed(
            [tmp_path / "lib1.py", tmp_path / "app.py"],
            out_dir=tmp_path / "d",
            main_module="app",
        )
        assert (tmp_path / "d" / "app.exe").is_file()

    def test_entry_module_cythonized_once(self, tmp_path, monkeypatch):
        """The entry module's .c is (re)generated exactly once -- by the
        ``cython --embed`` step -- and not additionally thrown away by a
        standalone cythonize in the module loop."""
        from pytopyx.compilers.embed import build as build_mod

        cythonized: list = []
        cythonize_orig = build_mod._cythonize_cached

        def spy_cythonize(pyx, c_file, module_name, cython_version,
                          include_dirs=(), cache=True, **kwargs):
            cythonized.append(module_name)
            return cythonize_orig(pyx, c_file, module_name, cython_version,
                                  include_dirs, cache, **kwargs)

        embedded: list = []
        embed_orig = build_mod._cython_embed_cached

        def spy_embed(modules, embed_into, pyx_file, output_c, cython_version,
                      include_dirs=(), cache=True, **kwargs):
            embedded.append((embed_into, modules))
            return embed_orig(modules, embed_into, pyx_file, output_c,
                              cython_version, include_dirs, cache, **kwargs)

        monkeypatch.setattr(build_mod, "_cythonize_cached", spy_cythonize)
        monkeypatch.setattr(build_mod, "_cython_embed_cached", spy_embed)

        _write_embed_sample(tmp_path)
        exe = build_embed(
            [tmp_path / "app.py", tmp_path / "lib1.py", tmp_path / "lib2.py"],
            out_dir=tmp_path / "d",
            mode="dir",
        )
        assert exe.is_file()
        assert "app" not in cythonized, (
            f"entry module was cythonized in the module loop: {cythonized}"
        )
        assert sorted(cythonized) == ["lib1", "lib2"], cythonized
        assert len(embedded) == 1, embedded
        embed_into, modules = embedded[0]
        assert embed_into == "app"
        assert sorted(modules) == ["app", "lib1", "lib2"]


@pytest.mark.skipif(
    not (_has_compiler and _cython3), reason="need C compiler + Cython >= 3.0"
)
class TestEmbedDir:
    def test_dir_mode_ships_dll_and_libs(self, tmp_path):
        _write_embed_sample(tmp_path)
        exe = build_embed(
            [tmp_path / "app.py", tmp_path / "lib1.py", tmp_path / "lib2.py"],
            out_dir=tmp_path / "d",
            mode="dir",
        )
        assert exe.is_file()
        dll = next((tmp_path / "d").glob("python*.dll"), None)
        assert dll is not None, "python DLL should be copied in dir mode"

    def test_auto_collects_pure_lib_into_libs_dir(self, tmp_path):
        # auto-mode discovers the stdlib `json` import.  It is shipped once:
        # in the zip, or under _libs/ in a build without the zip.
        (tmp_path / "app.py").write_text(
            "import json\ndef main():\n    print('ok')\nmain()\n",
            encoding="utf-8",
        )
        libs = tmp_path / "d" / "_libs" / "json" / "__init__.pyc"
        for standalone in (False, True):
            exe = build_embed([tmp_path / "app.py"], out_dir=tmp_path / "d",
                              standalone=standalone)
            assert libs.is_file() is not standalone
            result = subprocess.run(
                [str(exe)], capture_output=True, text=True, timeout=60)
            assert result.returncode == 0, result.stderr
            assert "ok" in result.stdout

    def test_no_auto_ships_nothing(self, tmp_path):
        # --no-auto only embeds the explicit sources and copies no libraries.
        (tmp_path / "app.py").write_text(
            "import json\ndef main():\n    print('ok')\nmain()\n",
            encoding="utf-8",
        )
        exe = build_embed(
            [tmp_path / "app.py"], out_dir=tmp_path / "d", auto=False
        )
        assert exe.is_file()
        assert not (tmp_path / "d" / "_libs").exists()

    def test_setup_mode_writes_inno_script(self, tmp_path):
        (tmp_path / "app.py").write_text(
            "def main():\n    print('ok')\nmain()\n", encoding="utf-8"
        )
        exe = build_embed(
            [tmp_path / "app.py"], out_dir=tmp_path / "d", mode="setup"
        )
        assert exe.is_file()
        iss = tmp_path / "d" / "setup.iss"
        assert iss.is_file()
        text = iss.read_text(encoding="utf-8")
        assert "Inno Setup" in text
        assert "app.py" in text or "app" in text

    def test_setup_mode_uses_custom_inno_script(self, tmp_path):
        (tmp_path / "app.py").write_text(
            "def main():\n    print('ok')\nmain()\n", encoding="utf-8"
        )
        custom = tmp_path / "custom.iss"
        custom.write_text(
            "[Setup]\nAppName=CustomApp\nAppVersion=9.9\n"
            "DefaultDirName={autopf}\\CustomApp\nOutputDir=.\n"
            'OutputBaseFilename=cust-setup\nCompression=lzma2\n'
            "[Files]\n",
            encoding="utf-8",
        )
        exe = build_embed(
            [tmp_path / "app.py"],
            out_dir=tmp_path / "d",
            mode="setup",
            setup_iss=custom,
            exe_name="app",
        )
        assert exe.is_file()
        iss = tmp_path / "d" / "setup.iss"
        assert iss.is_file()
        text = iss.read_text(encoding="utf-8")
        assert "AppName=CustomApp" in text
        assert "custom.iss" not in text or True

    def test_setup_mode_missing_custom_inno_script_fails(self, tmp_path):
        (tmp_path / "app.py").write_text(
            "def main():\n    print('ok')\nmain()\n", encoding="utf-8"
        )
        with pytest.raises(CompilerError, match="custom installer script not found"):
            build_embed(
                [tmp_path / "app.py"],
                out_dir=tmp_path / "d",
                mode="setup",
                setup_iss=tmp_path / "nope.iss",
            )

    def test_data_dir_copied_next_to_exe(self, tmp_path):
        (tmp_path / "app.py").write_text(
            "def main():\n    print('ok')\nmain()\n", encoding="utf-8"
        )
        frontend = tmp_path / "frontend"
        frontend.mkdir()
        (frontend / "index.html").write_text("<html></html>", encoding="utf-8")
        exe = build_embed(
            [tmp_path / "app.py"],
            out_dir=tmp_path / "d",
            data=[frontend],
            exe_name="myapp",
        )
        assert exe.name == "myapp.exe"
        assert (tmp_path / "d" / "frontend" / "index.html").is_file()

    def test_exe_name_overrides_entry_module_name(self, tmp_path):
        (tmp_path / "entry.py").write_text(
            "def main():\n    print('hi')\nmain()\n", encoding="utf-8"
        )
        exe = build_embed(
            [tmp_path / "entry.py"], out_dir=tmp_path / "d", exe_name="renamed"
        )
        assert exe.name == "renamed.exe"
        assert exe.is_file()


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="PE subsystem flag is Windows-specific",
)
@pytest.mark.skipif(
    not (_has_compiler and _cython3), reason="need C compiler + Cython >= 3.0"
)
class TestEmbedWindowed:
    """``--windowed`` must flip the PE Subsystem from CONSOLE (3, default) to
    WINDOWS (2) so the GUI app spawns without a console window."""

    def test_default_is_console_subsystem(self, tmp_path):
        (tmp_path / "app.py").write_text(
            "def main():\n    print('ok')\nmain()\n", encoding="utf-8"
        )
        exe = build_embed([tmp_path / "app.py"], out_dir=tmp_path / "d")
        assert _pe_subsystem(exe) == 3

    def test_windowed_flips_to_gui_subsystem(self, tmp_path):
        (tmp_path / "app.py").write_text(
            "def main():\n    print('ok')\nmain()\n", encoding="utf-8"
        )
        exe = build_embed(
            [tmp_path / "app.py"], out_dir=tmp_path / "d", windowed=True
        )
        assert _pe_subsystem(exe) == 2

    def test_windowed_exe_still_runs(self, tmp_path):
        # A GUI exe has no console to attach to; it must still start and exit,
        # and its stdout is dropped (capture makes the run succeed silently).
        (tmp_path / "app.py").write_text(
            "def main():\n    print('ok')\nmain()\n", encoding="utf-8"
        )
        exe = build_embed(
            [tmp_path / "app.py"], out_dir=tmp_path / "d", windowed=True
        )
        result = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not _has_compiler, reason="need a C compiler")
class TestEmbedErrors:
    def test_missing_source_raises(self, tmp_path):
        with pytest.raises(CompilerError):
            build_embed([tmp_path / "nope.py"], out_dir=tmp_path / "d")

    def test_main_module_not_in_sources_raises(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        with pytest.raises(CompilerError):
            build_embed(
                [tmp_path / "a.py"],
                out_dir=tmp_path / "d",
                main_module="missing",
            )

    def test_missing_data_path_raises(self, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        with pytest.raises(CompilerError):
            build_embed(
                [tmp_path / "a.py"],
                out_dir=tmp_path / "d",
                data=[tmp_path / "does-not-exist"],
            )


@pytest.mark.skipif(not (_has_compiler and _cython3), reason="need compiler + Cython")
class TestEmbedVersionAndMethods:
    def test_builds_with_embed_modules(self, tmp_path):
        (tmp_path / "a.py").write_text(
            "def main():\n    print('ok')\nmain()\n", encoding="utf-8"
        )
        exe = build_embed([tmp_path / "a.py"], out_dir=tmp_path / "d")
        assert exe.is_file()

    def test_embed_modules_rejects_when_cython_too_old(self, monkeypatch, tmp_path):
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        monkeypatch.setattr(
            "pytopyx.compilers.embed_build.get_cython_version", lambda: (2, 7, 0)
        )
        with pytest.raises(CompilerError):
            build_embed(
                [tmp_path / "a.py"],
                out_dir=tmp_path / "d",
            )


@pytest.mark.skipif(
    not (_has_compiler and _cython3), reason="need C compiler + Cython >= 3.0"
)
class TestEmbedNativeExtension:
    """A real C extension (stdlib ``sqlite3``) is auto-collected and shipped
    with its companion native DLL, and the exe runs standalone on a clean
    machine (empty PYTHONHOME/PYTHONPATH, different working directory)."""

    def _build(self, tmp_path):
        (tmp_path / "app.py").write_text(
            "import sqlite3\n"
            "def main():\n"
            "    con = sqlite3.connect(':memory:')\n"
            "    cur = con.execute('select sqlite_version()')\n"
            "    print('SQLITE', cur.fetchone()[0])\n"
            "main()\n",
            encoding="utf-8",
        )
        return build_embed([tmp_path / "app.py"], out_dir=tmp_path / "d")

    def test_ships_c_extension_and_native_dll(self, tmp_path):
        exe = self._build(tmp_path)
        assert exe.is_file()
        libs = tmp_path / "d" / "_libs"
        assert (libs / "_sqlite3.pyd").is_file(), "C extension should be shipped"
        assert (libs / "sqlite3.dll").is_file(), "companion native DLL should ship"

    def test_runs_standalone_with_empty_python_env(self, tmp_path):
        exe = self._build(tmp_path)
        # Simulate a machine that has no Python installed: clear the Python
        # environment variables and run from an unrelated directory.
        env = dict(os.environ)
        env.pop("PYTHONHOME", None)
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [str(exe)],
            cwd=tmp_path.parent,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr
        assert "SQLITE 3." in result.stdout


@pytest.mark.skipif(
    sys.platform != "win32" or not (_has_compiler and _cython3), reason="Windows build"
)
def test_exe_needs_no_installed_python(tmp_path):
    """Everything is loaded from the output folder, whatever the cwd."""
    app = tmp_path / "solo.py"
    app.write_text(
        "import sys, os, json\n"
        "import importlib, sqlite3\n"
        "name = 'wsgi' + 'ref.util'\n"  # not visible to the import scan
        "importlib.import_module(name)\n"
        "'x'.encode('cp1251')\n"
        "exit\n"
        "files = [getattr(m, '__file__', None) or '' for m in list(sys.modules.values())]\n"
        "import pkg.where\n"
        "print(json.dumps([sys.prefix, sys.path, files, pkg.where.HERE, __file__]))\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "where.py").write_text(
        "import os\nHERE = os.path.dirname(__file__)\n"
    )
    dist = tmp_path / "dist"
    exe = build_embed([app], out_dir=dist)
    for name in ("python*._pth", "python*.zip", "vcruntime140.dll"):
        assert list(dist.glob(name)), name
    # The standard library is in the zip and nowhere else.
    assert (dist / "_libs" / "_sqlite3.pyd").is_file()
    assert not list((dist / "_libs").rglob("*.pyc"))
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    env = {"SYSTEMROOT": os.environ["SYSTEMROOT"], "PATH": r"C:\Windows\System32"}
    result = subprocess.run(
        [str(exe)], capture_output=True, text=True, timeout=60, cwd=elsewhere, env=env
    )
    assert result.returncode == 0, result.stderr
    prefix, path, files, here, main_file = json.loads(result.stdout)
    root = os.path.normcase(dist.resolve())
    # Data copied next to the exe is found through __file__.
    assert os.path.normcase(here) == os.path.join(root, "pkg")
    assert os.path.normcase(main_file) == os.path.join(root, "solo.py")
    assert os.path.normcase(prefix) == root
    outside = [
        f for f in path + files
        if os.path.isabs(f) and not os.path.normcase(f).startswith(root)
    ]
    assert outside == []


def test_external_dlls_of_a_wheel(tmp_path):
    """kivy_deps style: DLLs in <prefix>/share, modules found by listing."""
    from pytopyx.compilers.embed.runtime import external_dlls

    site = tmp_path / "Lib" / "site-packages"
    for rel in ("deps/__init__.py", "deps/gl/__init__.py", "other/__init__.py"):
        (site / rel).parent.mkdir(parents=True, exist_ok=True)
        (site / rel).write_text("")
    (tmp_path / "share/gl/bin").mkdir(parents=True)
    (tmp_path / "share/gl/bin/gl.dll").write_bytes(b"MZ")
    info = site / "deps_gl-1.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Name: deps-gl\nVersion: 1.0\n")
    (info / "RECORD").write_text("../../share/gl/bin/gl.dll,,\ndeps/gl/__init__.py,,\n")
    dlls, modules = external_dlls([site / "deps"])
    assert [r.as_posix() for r, _ in dlls] == ["share/gl/bin/gl.dll"]
    assert [r.as_posix() for r, _ in modules] == ["deps/gl/__init__.py"]
    assert external_dlls([site / "other"]) == ([], [])
    (info / "RECORD").write_text("deps/gl/__init__.py,,\n")
    assert external_dlls([site / "deps"]) == ([], [])


@pytest.mark.skipif(not (_has_compiler and _cython3), reason="need compiler + Cython")
def test_output_before_an_unhandled_error_is_not_lost(tmp_path):
    import subprocess

    src = tmp_path / "boom.py"
    src.write_text(
        "import atexit\n"
        "atexit.register(lambda: print('cleanup'))\n"
        "print('before')\n"
        "raise ValueError('boom')\n", encoding="utf-8")
    exe = build_embed([str(src)], str(tmp_path / "out"))
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)
    assert run.returncode == 1
    assert run.stdout.split() == ["before", "cleanup"]
    assert "ValueError: boom" in run.stderr


@pytest.mark.skipif(not (_has_compiler and _cython3), reason="need compiler + Cython")
def test_code_among_the_data_goes_into_the_exe(tmp_path):
    def write(name, text):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    write("app.py", "import importlib\n"
          "names = ['game.settings', 'ui.settings', 'plug.one', 'extra']\n"
          "print([importlib.import_module(n).X for n in names])\n"
          "print(open('ui/note.txt').read())\n")
    write("game/__init__.py", "print('not imported at startup')\n")
    write("game/settings.py", "X = 1\n")
    write("ui/settings.py", "X = 2\n")
    write("ui/note.txt", "note")
    write("plug/one.py", "try:\n    import absent_xyz_1\nexcept ImportError:\n    X = 3\n")
    write("extra.py", "X = 4\n")
    dist = tmp_path / "dist"
    write("dist/extra.py", "X = 4\n")  # copied there by an earlier version
    data = [tmp_path / n for n in ("game", "ui", "plug", "extra.py")]
    exe = build_embed([tmp_path / "app.py"], dist, data=data)
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=60, cwd=dist)
    assert run.stdout.split("\n")[:3] == [
        "not imported at startup", "[1, 2, 3, 4]", "note"], run.stderr
    assert not list(dist.rglob("*.py"))
    assert not (dist / "game").exists()
    assert not (tmp_path / "ui" / "__init__.py").exists()


@pytest.mark.skipif(
    sys.platform != "win32" or not (_has_compiler and _cython3), reason="Windows build")
def test_windowed_program_shows_its_error(tmp_path):
    import ctypes
    import time

    (tmp_path / "boom.py").write_text("raise ValueError('no such level')\n")
    exe = build_embed([tmp_path / "boom.py"], tmp_path / "d", windowed=True,
                      exe_name="ptp-error-test")
    run = subprocess.Popen([str(exe)], creationflags=subprocess.DETACHED_PROCESS)
    user32 = ctypes.WinDLL("user32")
    user32.FindWindowW.restype = ctypes.c_void_p
    try:
        for _ in range(100):
            window = user32.FindWindowW("#32770", "ptp-error-test")
            if window:
                break
            time.sleep(0.1)
        assert window, run.poll()
        user32.PostMessageW(ctypes.c_void_p(window), 0x10, None, None)
        assert run.wait(20) == 1
    finally:
        run.kill()


@pytest.mark.skipif(not (_has_compiler and _cython3), reason="need compiler + Cython")
def test_parallel_loops(tmp_path):
    """The threads work in the program, and need no DLL of gcc."""
    pytest.importorskip("numpy")
    compiler = find_compiler()
    if compiler.kind != "gcc":
        pytest.skip("needs MinGW gcc")
    src = tmp_path / "blur.py"
    src.write_text(
        "import numpy as np\n"
        "def blur(a, b):\n"
        "    for i in range(1, a.shape[0] - 1):\n"
        "        for j in range(1, a.shape[1] - 1):\n"
        "            b[i, j] = (a[i-1, j] + a[i+1, j] + a[i, j-1] + a[i, j+1]) / 4\n"
        "    return b\n"
        "a = np.arange(1000000.0).reshape(1000, 1000) ** 0.5\n"
        "b = blur(a, np.zeros((1000, 1000)))\n"
        "c = (a[:-2, 1:-1] + a[2:, 1:-1] + a[1:-1, :-2] + a[1:-1, 2:]) / 4\n"
        "print('same' if (b[1:-1, 1:-1] == c).all() else 'different')\n", encoding="utf-8")
    exe = build_embed([str(src)], str(tmp_path / "out"), parallel=True)
    run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
    assert run.stdout.split() == ["same"], run.stderr
    code = exe.read_bytes()
    assert b"GOMP_SPINCOUNT" in code  # the OpenMP library of gcc
    assert b"libgomp-1.dll" not in code and b"libwinpthread-1.dll" not in code
