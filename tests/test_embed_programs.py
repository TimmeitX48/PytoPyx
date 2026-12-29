"""Which executables ``build_embed`` may delete from the output folder."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

import pytopyx.compilers.embed.build as build
from pytopyx.compilers import CompilerError
from pytopyx.compilers.discovery import Compiler

SUFFIX = ".exe" if sys.platform == "win32" else ""


@pytest.fixture
def embed(tmp_path, monkeypatch):
    """``build_embed`` with the external tools replaced by stubs."""
    monkeypatch.setenv("PYTOPYX_CCACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(build, "_check_platform", lambda: None)
    monkeypatch.setattr(build, "_cython_version", lambda: (3, 1, 0))
    monkeypatch.setattr(build, "_cythonize_cached", lambda pyx, c, *a, **k: c.write_text(""))
    monkeypatch.setattr(build, "_cython_embed_cached", lambda **k: k["output_c"].write_text(""))
    monkeypatch.setattr(
        build, "_compile_c_to_obj_cached", lambda cc, c, obj, *a, **k: obj.write_text(""))
    monkeypatch.setattr(
        build, "_link_embed_cached",
        lambda cc, main, objs, exe, *a, **k: exe.write_bytes(b"MZ " + exe.name.encode()))
    (tmp_path / "app.py").write_text("print(1)\n", encoding="utf-8")
    out = tmp_path / "dist"
    out.mkdir()

    def run(name="app", **options):
        return build.build_embed(
            [tmp_path / "app.py"], out, Compiler("gcc", "gcc", Path(sys.executable)),
            exe_name=name, auto=False, standalone=False, **options)

    run.out = out
    return run


def test_foreign_programs_are_kept(embed):
    foreign = embed.out / "other.exe"
    foreign.write_bytes(b"MZ foreign")
    assert embed("one").is_file()
    embed("two")
    assert foreign.read_bytes() == b"MZ foreign"


def test_own_program_of_the_previous_build_is_removed(embed):
    old = embed("one")
    new = embed("two")
    assert new == embed.out / f"two{SUFFIX}" and new.is_file()
    assert not old.exists()


def test_replaced_program_is_no_longer_ours(embed):
    old = embed("one")
    old.write_bytes(b"MZ something else")
    embed("two")
    assert old.read_bytes() == b"MZ something else"


@pytest.mark.parametrize("stage", ["_cython_version", "_link_embed_cached"])
def test_failed_build_deletes_nothing(embed, monkeypatch, stage):
    old = embed("one")
    foreign = embed.out / "other.exe"
    foreign.write_bytes(b"MZ foreign")

    def fail(*args, **kwargs):
        raise CompilerError("no")

    monkeypatch.setattr(build, stage, fail)
    for name in ("one", "two"):
        with pytest.raises(CompilerError):
            embed(name)
    assert old.read_bytes() == b"MZ " + old.name.encode()
    assert foreign.is_file()


def test_own_installer_is_replaced_and_foreign_one_kept(embed, monkeypatch):
    foreign = embed.out / "other-setup.exe"
    foreign.write_bytes(b"MZ foreign")

    def installer(out):
        script = (out / "setup.iss").read_text(encoding="utf-8")
        name = "one" if "one-setup" in script else "two"
        setup = out / f"{name}-setup.exe"
        setup.write_bytes(b"MZ setup")
        return setup

    monkeypatch.setattr(build, "_run_installer", installer)
    embed("one", mode="setup")
    embed("two", mode="setup")
    assert sorted(p.name for p in embed.out.glob("*-setup.exe")) == [
        "other-setup.exe", "two-setup.exe"]


def test_lost_record_only_keeps_more_files(embed, tmp_path):
    old = embed("one")
    shutil.rmtree(tmp_path / "cache")
    embed("two")
    assert old.is_file()


def test_options_are_the_parameters_of_build_embed():
    import dataclasses
    import inspect

    fields = [f.name for f in dataclasses.fields(build._Options)]
    assert fields == list(inspect.signature(build.build_embed).parameters)


def test_stages_report_progress_and_write_the_log(embed, tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("hi", encoding="utf-8")
    (web / "helper.py").write_text("X = 1\n", encoding="utf-8")
    events = []
    log = tmp_path / "logs" / "build.log"
    embed(data=[web], log=log, progress=events.append, jobs=1)
    phases = list(dict.fromkeys(e["phase"] for e in events))
    assert phases == ["graph", "translate", "cythonize", "compile", "link", "data", "done"]
    first = next(e for e in events if e["phase"] == "translate")
    assert first["modules"] == ["app", "web.helper"]
    assert str(tmp_path / "app.py") in first["inputs"]
    # The code is in the program, only the other files are copied.
    assert [p.name for p in (embed.out / "web").iterdir()] == ["index.html"]
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("bundled data: ") and "timings:" in lines[-1]


def test_packed_assets_replace_the_copies(embed, tmp_path, monkeypatch):
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("hi", encoding="utf-8")
    tool = tmp_path / "tool.dll"
    tool.write_bytes(b"MZ")

    def pack(work, src, pak, *rest):
        pak.parent.mkdir(parents=True)
        pak.write_bytes(b"pak")

    monkeypatch.setattr(build, "_pack_data_dir", pack)
    monkeypatch.setattr(build, "_set_hidden_attributes", lambda folder: None)
    tools = dict(vpk=tool, assets_dll=tool, vpk_dll=tool)
    embed(data=[web])
    assert (embed.out / "web").is_dir()
    embed(data=[web], pack_assets=True, **tools)
    assert not (embed.out / "web").exists()
    packed = sorted(p.relative_to(embed.out).as_posix()
                    for p in embed.out.rglob("*") if p.is_file())
    assert packed == ["_resources/vpk/assetsrv.dll", "_resources/vpk/unvpk.dll",
                      "_resources/web/web.pak", f"app{SUFFIX}"]
    with pytest.raises(CompilerError, match="appears twice"):
        embed(data=[web, web], pack_assets=True, **tools)


@pytest.mark.skipif(sys.platform == "win32", reason="embed works on Windows")
def test_embed_is_refused_outside_windows(tmp_path):
    (tmp_path / "app.py").write_text("print(1)\n", encoding="utf-8")
    with pytest.raises(CompilerError, match="works on Windows only"):
        build.build_embed([tmp_path / "app.py"], tmp_path / "dist")
