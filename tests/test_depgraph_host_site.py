from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from pytopyx import depgraph


def _make_sp(under: Path) -> Path:
    sp = under / "Lib" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    return sp


@pytest.fixture(autouse=True)
def _clean_host_env(monkeypatch):
    monkeypatch.delenv("PYTOPYX_SITE", raising=False)
    monkeypatch.delenv("PYTOPYX_NO_HOST_SITE", raising=False)
    depgraph._host_site_cache.clear()


def test_host_site_packages_disabled_by_env(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTOPYX_NO_HOST_SITE", "1")
    assert depgraph._host_site_packages() == []


def test_host_site_packages_explicit_pytopyx_site(tmp_path):
    a = _make_sp(tmp_path / "A")
    b = _make_sp(tmp_path / "B")
    os.environ["PYTOPYX_SITE"] = f"{a}{os.pathsep}{b}"
    result = depgraph._host_site_packages()
    assert a in result
    assert b in result


def test_host_site_packages_uses_launcher_when_no_env(tmp_path, monkeypatch):
    fake = _make_sp(tmp_path / "Fake")
    monkeypatch.setattr(depgraph, "_py_launcher_site", lambda: fake)
    monkeypatch.setattr(depgraph, "_known_locations", lambda: [])
    result = depgraph._host_site_packages()
    assert fake in result


def test_default_sys_dirs_include_host_site(tmp_path, monkeypatch):
    sp = _make_sp(tmp_path / "Host")
    monkeypatch.setattr(depgraph, "_host_site_packages", lambda: [sp])
    dirs = depgraph.DependencyGraph()._default_sys_dirs()
    assert sp in dirs


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_known_locations_discovers_installed_python(tmp_path, monkeypatch):
    sp = _make_sp(tmp_path / "Python312")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("ProgramFiles", "C:/no-such-programs")
    result = depgraph._known_locations()
    assert sp in result


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_packages_of_the_same_python_come_first(tmp_path, monkeypatch):
    own = _make_sp(tmp_path / f"Python{sys.version_info[0]}{sys.version_info[1]}")
    for name in ("Python27", "Python399"):
        _make_sp(tmp_path / name)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("ProgramFiles", "C:/no-such-programs")
    found = depgraph._known_locations()
    assert found[0] == own and len(found) >= 3


def test_launcher_site_none_on_nonzero_exit(monkeypatch):
    monkeypatch.setattr(depgraph, "subprocess", _FakeSubprocess(returncode=1))
    assert depgraph._py_launcher_site() is None


class _FakeSubprocess:
    def __init__(self, returncode: int):
        self._returncode = returncode

    def run(self, *args, **kwargs):
        class Proc:
            returncode = self._returncode
            stdout = ""

        return Proc()