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
