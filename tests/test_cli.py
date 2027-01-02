"""Tests for the CLI entry points (module + root script)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from pytopyx.cli import main
from pytopyx.compilers import NO_COMPILER_MESSAGE, Compiler

ROOT = Path(__file__).parent.parent


@pytest.fixture
def cli_input(tmp_path: Path) -> Path:
    f = tmp_path / "input.py"
    f.write_text(
        "def add(a: float, b: float):\n    return a + b\n"
        "def main():\n    total = 0\n    for i in range(10):\n        total += i\n    return total\n",
        encoding="utf-8",
    )
    return f


def test_cli_writes_and_reports(cli_input, tmp_path, capsys):
    dest = tmp_path / "out.pyx"
    rc = main([str(cli_input), str(dest)])
    assert rc == 0
    assert dest.exists()
    captured = capsys.readouterr()
    assert "Applied " in captured.out
    assert "double" in captured.out


def test_cli_default_dest(cli_input, tmp_path):
    # default output path is <input>.pyx
    rc = main([str(cli_input)])
    assert rc == 0
    assert (tmp_path / "input.pyx").exists()


def test_cli_default_dest_from_backup(cli_input, tmp_path):
    # a *.py.bak source still maps to the importable module name (input.pyx,
    # not input.py.pyx)
    backup = tmp_path / "input.py.bak"
    backup.write_text(cli_input.read_text(encoding="utf-8"), encoding="utf-8")
    rc = main([str(backup)])
    assert rc == 0
    assert (tmp_path / "input.pyx").exists()
    assert not (tmp_path / "input.py.pyx").exists()


def test_cli_no_write(cli_input, capsys):
    rc = main([str(cli_input), "--no-write"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "Applied" in captured.out


def test_root_script_invocation(cli_input, tmp_path):
    dest = tmp_path / "out.pyx"
    result = subprocess.run(
        [sys.executable, str(ROOT / "translator.py"), str(cli_input), str(dest)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert dest.exists()


def test_cli_writes_detailed_log(cli_input, tmp_path):
    dest = tmp_path / "out.pyx"
    log = tmp_path / "out.log"
    rc = main([str(cli_input), str(dest), "--log", str(log)])
    assert rc == 0
    assert log.exists()
    text = log.read_text(encoding="utf-8")
    assert "parsed" in text
    assert "wrote" in text


def test_cli_default_log_path(cli_input, tmp_path):
    dest = tmp_path / "out.pyx"
    rc = main([str(cli_input), str(dest)])
    assert rc == 0
    assert (tmp_path / "out.log").exists()


def test_cli_no_log_skips_log_file(cli_input, tmp_path, capsys):
    dest = tmp_path / "out.pyx"
    rc = main([str(cli_input), str(dest), "--no-log"])
    assert rc == 0
    assert dest.exists()
    assert not (tmp_path / "out.log").exists()
    captured = capsys.readouterr()
    assert "detailed log: " not in captured.out
    assert "suppressed" in captured.out


def test_cli_explicit_log_wins_over_no_log(cli_input, tmp_path):
    dest = tmp_path / "out.pyx"
    log = tmp_path / "custom.log"
    rc = main([str(cli_input), str(dest), "--no-log", "--log", str(log)])
    assert rc == 0
    assert log.exists()


@pytest.mark.parametrize("argv", [["--version"], ["build", "--version"], ["embed", "--version"], ["clean-temp", "--version"]])
def test_cli_version_flag(argv, capsys):
    from pytopyx._version import __version__

    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    assert excinfo.value.code == 0
    captured = capsys.readouterr()
    assert __version__ in captured.out


def test_cli_version_value_matches_package():
    from pytopyx import __version__ as pkg_version
    from pytopyx._version import __version__ as source_version

    assert source_version == pkg_version


def test_cli_strict_fails_on_untyped(cli_input, tmp_path, capsys):
    # cli_input has fully-typed functions -> strict passes.
    rc = main([str(cli_input), "--strict", "--no-write", "--quiet"])
    assert rc == 0

    # a Cython keyword as a name forces a warning -> strict exits 1
    untyped = tmp_path / "opaque.py"
    untyped.write_text(
        "def f(include):\n    return include\n", encoding="utf-8"
    )
    rc = main([str(untyped), "--strict", "--no-write", "--quiet"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "strict" in captured.err


def test_cli_quiet_suppresses_stdout(cli_input, capsys):
    rc = main([str(cli_input), "--no-write", "--quiet"])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""


def test_cli_config_prelude(cli_input, tmp_path):
    import json

    cfg = tmp_path / "ext.json"
    cfg.write_text(
        json.dumps(
            {"extern_headers": [{"header": "math.h", "declarations": ["double sin(double x)"]}]}
        ),
        encoding="utf-8",
    )
    dest = tmp_path / "out.pyx"
    rc = main([str(cli_input), str(dest), "--config", str(cfg), "--quiet"])
    assert rc == 0
    assert 'cdef extern from "math.h":' in dest.read_text(encoding="utf-8")


def test_cli_bad_config_exits_2(cli_input, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{ not json", encoding="utf-8")
    rc = main([str(cli_input), "--config", str(bad), "--no-write"])
    assert rc == 2


# ----------------------------------------------------------------------
# embed subcommand
# ----------------------------------------------------------------------


def _write_embed_src(tmp_path: Path):
    (tmp_path / "app.py").write_text(
        "import lib1\n"
        "def main():\n"
        "    print('v', lib1.f(2.0))\n"
        "main()\n",
        encoding="utf-8",
    )
    (tmp_path / "lib1.py").write_text(
        "def f(a):\n    return a * 3\n", encoding="utf-8"
    )
    return tmp_path


def test_cli_embed_no_sources_exits_error(capsys):
    # argparse raises SystemExit (status 2) when the required INPUT.py is missing
    with pytest.raises(SystemExit) as excinfo:
        main(["embed"])
    assert excinfo.value.code == 2


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_cli_embed_missing_source_exits_error(tmp_path, capsys):
    rc = main(["embed", str(tmp_path / "missing.py")])
    assert rc == 1
    captured = capsys.readouterr()
    assert "source file not found" in captured.err


def test_cli_embed_dispatch_no_compiler(tmp_path, monkeypatch, capsys):
    # Even with no compiler, it should print the compiler-required error
    # message rather than crash.
    monkeypatch.chdir(tmp_path)
    src = _write_embed_src(tmp_path)
    rc = main(["embed", str(src / "app.py"), str(src / "lib1.py")])
    captured = capsys.readouterr()
    assert rc in (0, 1, 2)
    assert "PytoPyx embed" in captured.out or "error" in captured.err


# ----------------------------------------------------------------------
# build subcommand (with mocked toolchain)
# ----------------------------------------------------------------------


@pytest.fixture
def fake_gcc_compiler():
    return [
        Compiler("gcc", "MinGW-w64 gcc", Path("C:/gcc/bin/gcc.exe")),
    ]


def _patch_cli_build(monkeypatch, compilers, pyd_built=None):
    """Stub the build toolchain inside ``pytopyx.cli``."""
    import pytopyx.cli as cli

    monkeypatch.setattr(cli, "discover_compilers", lambda: compilers)
    monkeypatch.setattr(cli, "find_compiler", lambda *a, **k: compilers[0] if compilers else None)
    monkeypatch.setattr(
        cli, "build_pyd",
        lambda src, out, compiler=None, **k: Path(out) / "fib.pyd",
    )


@pytest.fixture
def cli_sample(tmp_path: Path) -> Path:
    f = tmp_path / "fib.py"
    f.write_text(
        "def fib(n):\n    if n < 2:\n        return n\n    return fib(n-1) + fib(n-2)\n",
        encoding="utf-8",
    )
    return f


def test_cli_build_uses_compiler(cli_sample, fake_gcc_compiler, tmp_path, capsys, monkeypatch):
    _patch_cli_build(monkeypatch, fake_gcc_compiler)
    out = tmp_path / "build"
    rc = main(["build", str(cli_sample), "-o", str(out)])
    assert rc == 0
    captured = capsys.readouterr()
    assert "compilers found" in captured.out
    assert "MinGW" in captured.out
    assert "fib.pyd" in captured.out


def test_cli_build_default_out(cli_sample, fake_gcc_compiler, monkeypatch, capsys):
    import pytopyx.cli as cli

    _patch_cli_build(monkeypatch, fake_gcc_compiler)
    rc = main(["build", str(cli_sample)])
    assert rc == 0


def test_cli_build_no_compiler_exits_2(cli_sample, tmp_path, capsys, monkeypatch):
    _patch_cli_build(monkeypatch, [])
    rc = main(["build", str(cli_sample)])
    assert rc == 2
    captured = capsys.readouterr()
    assert "no C compiler" in captured.err
    assert NO_COMPILER_MESSAGE in captured.err


def test_cli_explicit_compiler_needs_no_discovery(cli_sample, tmp_path, monkeypatch):
    _patch_cli_build(monkeypatch, [])
    gcc = tmp_path / "gcc.exe"
    gcc.write_bytes(b"")
    assert main(["build", str(cli_sample), "--compiler", str(gcc)]) == 0
    assert main(["build", str(cli_sample), "--compiler", str(tmp_path / "no.exe")]) == 2


def test_cli_compilers_lists_and_marks_default(fake_gcc_compiler, monkeypatch, capsys):
    _patch_cli_build(monkeypatch, fake_gcc_compiler)
    assert main(["compilers"]) == 0
    assert capsys.readouterr().out.startswith("* [gcc]")
    _patch_cli_build(monkeypatch, [])
    assert main(["compilers"]) == 2
    assert NO_COMPILER_MESSAGE in capsys.readouterr().out


def test_cli_build_compiler_error_exits_1(cli_sample, fake_gcc_compiler, monkeypatch, capsys):
    import pytopyx.cli as cli
    from pytopyx.compilers import CompilerError

    _patch_cli_build(monkeypatch, fake_gcc_compiler)
    monkeypatch.setattr(
        cli, "build_pyd",
        lambda *a, **k: (_ for _ in ()).throw(CompilerError("gcc failed")),
    )
    rc = main(["build", str(cli_sample)])
    assert rc == 1
    captured = capsys.readouterr()
    assert "gcc failed" in captured.err


def test_cli_build_prefer_cl_flag(cli_sample, monkeypatch, capsys):
    import pytopyx.cli as cli

    gcc = Compiler("gcc", "gcc", Path("gcc.exe"))
    msvc = Compiler("cl", "cl.exe", Path("cl.exe"))
    monkeypatch.setattr(cli, "discover_compilers", lambda: [gcc, msvc])
    monkeypatch.setattr(cli, "find_compiler", lambda prefer: msvc if prefer == "cl" else gcc)
    monkeypatch.setattr(cli, "build_pyd", lambda src, out, compiler=None, **k: Path(out) / "x.pyd")

    rc = main(["build", str(cli_sample), "--prefer", "cl"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "cl.exe" in captured.out


def test_cli_build_explicit_compiler_path(cli_sample, tmp_path, monkeypatch, capsys):
    import pytopyx.cli as cli

    monkeypatch.setattr(cli, "discover_compilers", lambda: [Compiler("gcc", "gcc", Path("gcc.exe"))])
    monkeypatch.setattr(cli, "build_pyd", lambda src, out, compiler=None, **k: Path(out) / "x.pyd")
    gcc = tmp_path / "gcc.exe"
    gcc.write_bytes(b"")
    rc = main(["build", str(cli_sample), "--compiler", str(gcc)])
    assert rc == 0


# ----------------------------------------------------------------------
# embed subcommand with a mocked toolchain
# ----------------------------------------------------------------------


def test_cli_embed_build_success(tmp_path, monkeypatch, capsys):
    import pytopyx.cli as cli
    from pytopyx.compilers import Compiler

    src = _write_embed_src(tmp_path)
    gcc = Compiler("gcc", "gcc", Path("gcc.exe"))
    monkeypatch.setattr(cli, "discover_compilers", lambda: [gcc])
    monkeypatch.setattr(cli, "find_compiler", lambda *a, **k: gcc)
    monkeypatch.setattr(cli, "build_embed", lambda **kw: tmp_path / "dist" / "app.exe")

    rc = main(["embed", str(src / "app.py"), str(src / "lib1.py")])
    assert rc == 0
    captured = capsys.readouterr()
    assert "built" in captured.out


def test_cli_embed_compiler_error_exits_1(tmp_path, monkeypatch, capsys):
    import pytopyx.cli as cli
    from pytopyx.compilers import Compiler, CompilerError

    src = _write_embed_src(tmp_path)
    gcc = Compiler("gcc", "gcc", Path("gcc.exe"))
    monkeypatch.setattr(cli, "discover_compilers", lambda: [gcc])
    monkeypatch.setattr(cli, "find_compiler", lambda *a, **k: gcc)
    monkeypatch.setattr(
        cli, "build_embed",
        lambda **kw: (_ for _ in ()).throw(CompilerError("link failed")),
    )
    rc = main(["embed", str(src / "app.py")])
    assert rc == 1
    captured = capsys.readouterr()
    assert "link failed" in captured.err


def test_cli_embed_no_auto_flag_passed(tmp_path, monkeypatch):
    import pytopyx.cli as cli
    from pytopyx.compilers import Compiler

    src = _write_embed_src(tmp_path)
    gcc = Compiler("gcc", "gcc", Path("gcc.exe"))
    monkeypatch.setattr(cli, "discover_compilers", lambda: [gcc])
    monkeypatch.setattr(cli, "find_compiler", lambda *a, **k: gcc)

    captured = {}

    def fake_build_embed(**kwargs):
        captured.update(kwargs)
        return tmp_path / "dist" / "app.exe"

    monkeypatch.setattr(cli, "build_embed", fake_build_embed)
    rc = main(["embed", str(src / "app.py"), "--no-auto"])
    assert rc == 0
    assert captured["auto"] is False
    assert captured["mode"] == "dir"


def test_cli_embed_asset_flags_passed(tmp_path, monkeypatch):
    import pytopyx.cli as cli
    from pytopyx.compilers import Compiler

    src = _write_embed_src(tmp_path)
    gcc = Compiler("gcc", "gcc", Path("gcc.exe"))
    monkeypatch.setattr(cli, "discover_compilers", lambda: [gcc])
    monkeypatch.setattr(cli, "find_compiler", lambda *a, **k: gcc)

    captured = {}

    def fake_build_embed(**kwargs):
        captured.update(kwargs)
        return tmp_path / "dist" / "app.exe"

    monkeypatch.setattr(cli, "build_embed", fake_build_embed)
    rc = main([
        "embed", str(src / "app.py"),
        "--pack-assets", "--vpk-key", "sekret", "--vpk-level", "3",
        "--strip-assets", "--assets-mode", "extract",
        "--log", str(tmp_path / "b.log"),
    ])
    assert rc == 0
    assert captured["pack_assets"] is True
    assert captured["vpk_key"] == "sekret"
    assert captured["vpk_level"] == 3
    assert captured["strip_assets"] is True
    assert captured["assets_mode"] == "extract"
    assert captured["log"] == str(tmp_path / "b.log")


# ----------------------------------------------------------------------
# clean-temp subcommand
# ----------------------------------------------------------------------


def test_cli_clean_temp_removes_stale(tmp_path, monkeypatch, capsys):
    import pytopyx.cli as cli

    captured = {}

    def fake_cleanup(older_than_days, force):
        captured["days"] = older_than_days
        captured["force"] = force
        return 1

    monkeypatch.setattr(cli, "cleanup_temp_dirs", fake_cleanup)
    rc = main(["clean-temp"])
    assert rc == 0
    assert captured["days"] == cli._STALE_WORK_AGE_DAYS
    assert captured["force"] is False
    out = capsys.readouterr().out
    assert "removed 1 temp dir(s)" in out


def test_cli_clean_temp_force(tmp_path, monkeypatch, capsys):
    import pytopyx.cli as cli

    captured = {}

    def fake_cleanup(older_than_days, force):
        captured["days"] = older_than_days
        captured["force"] = force
        return 3

    monkeypatch.setattr(cli, "cleanup_temp_dirs", fake_cleanup)
    rc = main(["clean-temp", "--all"])
    assert rc == 0
    assert captured["days"] == 0
    assert captured["force"] is True
    out = capsys.readouterr().out
    assert "removed 3 temp dir(s)" in out





def test_gui_command(tmp_path, monkeypatch, capsys):
    from pytopyx import cli

    started = []
    monkeypatch.setattr(cli.sys, "executable", str(tmp_path / "pytopyx.exe"))
    monkeypatch.setattr(cli.subprocess, "Popen", started.append)
    assert cli.main(["gui"]) == 1
    assert "releases" in capsys.readouterr().err
    window = tmp_path / "pytopyx-gui.exe"
    window.write_bytes(b"")
    assert cli.main(["gui", str(tmp_path / "app.py")]) == 0
    assert started == [[str(window.resolve()), str((tmp_path / "app.py").resolve())]]


# ----------------------------------------------------------------------
# mistakes on the command line
# ----------------------------------------------------------------------


@pytest.mark.parametrize("flag", ["-o", "--output"])
def test_cli_output_flag_translates(cli_input, tmp_path, flag):
    dest = tmp_path / "out.pyx"
    assert main([str(cli_input), flag, str(dest), "--no-log"]) == 0
    assert "cpdef double add" in dest.read_text(encoding="utf-8")


def test_cli_output_given_twice(cli_input, tmp_path):
    with pytest.raises(SystemExit):
        main([str(cli_input), str(tmp_path / "a.pyx"), "-o", str(tmp_path / "b.pyx")])


def test_cli_level_still_obfuscates(cli_input, tmp_path):
    dest = tmp_path / "protected"
    assert main([str(cli_input), "-o", str(dest), "--level", "basic", "--no-test"]) == 0
    assert (dest / "input.py").is_file()


def test_cli_folder_is_not_translated(tmp_path, capsys):
    assert main([str(tmp_path), "-o", str(tmp_path / "out")]) == 1
    assert "pytopyx obfuscate" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("command", [[], ["build"], ["embed"]])
@pytest.mark.parametrize("text, message", [
    (None, "source file not found"), ("def f(:\n", "cannot parse")])
def test_cli_reports_bad_source(tmp_path, monkeypatch, capsys, command, text, message):
    import pytopyx.cli as cli

    compiler = Compiler("gcc", "fake", tmp_path / "gcc.exe")
    monkeypatch.setattr(cli, "_pick_compiler", lambda *args: compiler)
    source = tmp_path / "bad.py"
    if text is not None:
        source.write_text(text, encoding="utf-8")
    if command == ["embed"] and text is not None and sys.platform != "win32":
        pytest.skip("embed works on Windows")
    out = ["-o", str(tmp_path / "out")] if command else []
    assert main([*command, str(source), *out]) == 1
    error = capsys.readouterr().err
    assert message in error and "Traceback" not in error
    if text is None:
        assert not list(tmp_path.iterdir())


def test_cli_clean_cache(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path))
    for kind in ("o", "programs"):
        (tmp_path / kind).mkdir()
        (tmp_path / kind / "entry").write_bytes(b"x")
    assert main(["clean-cache"]) == 0
    assert "removed 1 file(s)" in capsys.readouterr().out
    assert not (tmp_path / "o" / "entry").exists()
    assert (tmp_path / "programs" / "entry").exists()
