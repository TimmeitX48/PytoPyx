import runpy
import sys

import pytest

from pytopyx.cli import main
from pytopyx.obfuscate import _pytest_python, obfuscate
from pytopyx.obfuscation import build_sources


def test_build_sources_keep_imports(tmp_path):
    source = tmp_path / "app.py"
    module = tmp_path / "logic.py"
    source.write_text("from .logic import _get\nprint(_get())\n")
    module.write_text("def _get():\n    label = 'code sample'\n    return label\n")
    changed = build_sources({"pkg.app": source, "pkg.logic": module})
    assert "from .logic import _get" in changed["pkg.app"]
    assert "code sample" not in changed["pkg.logic"]
    assert "label" not in changed["pkg.logic"]
    assert "code sample" in module.read_text()
    assert set(tmp_path.iterdir()) == {source, module}


@pytest.mark.parametrize("launcher", ["pytopyx.exe", "pytopyx-gui.exe"])
def test_packaged_pytest_python(tmp_path, monkeypatch, launcher):
    monkeypatch.setattr(sys, "executable", str(tmp_path / launcher))
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ValueError, match="Python on PATH"):
        _pytest_python()
    python = tmp_path / "python.exe"
    python.touch()
    assert _pytest_python() == str(python)


@pytest.mark.parametrize("level", ["basic", "strings", "full"])
def test_roundtrip(tmp_path, level):
    source = tmp_path / "app.py"
    source.write_text('''"""Demo"""
from __future__ import annotations
from dataclasses import dataclass
__all__ = ["run"]
# remove me
@dataclass
class Record:
    amount: int
    def _twice(self):
        return self.amount * 2
    def get(self):
        return self._twice()

async def run(amount: int) -> str:
    """Hello"""
    item = Record(amount=amount)
    total = getattr(item, "get")()
    prefix = "привет"
    return f"{prefix} {total}"
''', encoding="utf8")
    result = tmp_path / "out"
    assert main([str(source), "-o", str(result), "--level", level, "--strip", "--no-test"]) == 0
    assert not list(tmp_path.rglob("*.json"))
    code = (result / source.name).read_text(encoding="utf8")
    assert all(name not in code for name in ("item", "total", "prefix", "_twice"))
    assert "remove me" not in code and "Hello" not in code
    assert ("привет" in code) == (level == "basic")
    namespace = runpy.run_path(str(result / source.name))
    with pytest.raises(StopIteration) as done:
        namespace["run"](amount=3).send(None)
    assert done.value.value == "привет 6"
    assert namespace["run"].__annotations__["amount"] == "int"


def test_package(tmp_path):
    project = tmp_path / "project"
    pkg = project / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("from ._impl import value\n")
    (pkg / "_impl.py").write_text('def value():\n    word = "abc"\n    return word\n')
    (project / "test_app.py").write_text('from pkg import value\ndef test_value(): assert value() == "abc"\n')
    dest = obfuscate(project, tmp_path / "out", level="full")
    assert not list(tmp_path.rglob("*.json"))
    assert not (dest / "pkg/_impl.py").exists()
    assert (pkg / "_impl.py").exists()
    assert "from ._0x" in (dest / "pkg/__init__.py").read_text()


def test_rollback(tmp_path, capsys):
    project = tmp_path / "project"
    project.mkdir()
    (project / "app.py").write_text('"""Doc"""\n')
    (project / "test_app.py").write_text('import app\ndef test_doc(): assert app.__doc__ == "Doc"\n')
    dest = tmp_path / "out"
    assert main(["obfuscate", str(project), "-o", str(dest), "--strip"]) == 1
    assert "--- original" in capsys.readouterr().err
    assert not dest.exists()
    assert (project / "app.py").read_text() == '"""Doc"""\n'


def test_opt_in_and_reflection(tmp_path):
    source = tmp_path / "module.py"
    source.write_text('''class Example: pass
def public(): return Example()
def preserved(): return public()
''')
    dest = obfuscate(source, tmp_path / "dest", rename_public=True, whitelist=["preserved"], check=False)
    namespace = runpy.run_path(str(dest / source.name))
    assert "Example" not in namespace and "public" not in namespace
    assert type(namespace["preserved"]()).__name__.startswith("_0x")
    source.write_text("def read():\n    name = 1\n    return locals()['name']\n")
    dest = obfuscate(source, tmp_path / "result", check=False)
    assert (dest / source.name).read_text() == source.read_text()


def test_patterns(tmp_path):
    if sys.version_info < (3, 10):
        pytest.skip("pattern matching needs Python 3.10")
    source = tmp_path / "match.py"
    source.write_text('''def f(x):
    match x:
        case {"a": value}: return value
        case "b": return "ok"
''')
    dest = obfuscate(source, tmp_path / "out", level="strings", check=False)
    f = runpy.run_path(str(dest / source.name))["f"]
    assert f({"a": 1}) == 1 and f("b") == "ok"


def test_missing_tests_and_existing_output(tmp_path):
    source = tmp_path / "app.py"
    source.write_text("x = 1")
    dest = tmp_path / "out"
    with pytest.raises(ValueError, match="No passing tests"):
        obfuscate(source, dest)
    assert not dest.exists()
    dest.mkdir()
    (dest / "previous").write_text("ok")
    with pytest.raises(ValueError, match="empty output"):
        obfuscate(source, dest, check=False)
    assert (dest / "previous").read_text() == "ok"
