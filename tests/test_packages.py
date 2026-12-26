"""Which installed packages a program is shipped with."""

import ast
import sys
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path

import pytest

from pytopyx.importscan import scan
from pytopyx.packages import PackageIndex, installed_signature, project_requirements

from .test_depgraph import _collect, _install, _write


@pytest.fixture
def site(tmp_path):
    folder = tmp_path / "site-packages"
    folder.mkdir()
    return folder


def _add(site, name, code, requires=(), **more):
    files = {f"{name}/__init__.py": code}
    files.update({f"{name}/{k}": v for k, v in more.pop("files", {}).items()})
    _write(site, files)
    return _install(site, name, list(files), requires, **more)


def _shipped(tmp_path, site, code, **kw):
    _write(tmp_path / "app", {"app.py": code})
    stdlib = Path(ast.__file__).parent
    # On Linux the C modules of the library have a folder of their own.
    dirs = [site, stdlib, stdlib / "lib-dynload"]
    graph = _collect(tmp_path / "app", "app.py", sys_dirs=dirs, **kw)
    assert not graph.errors, graph.errors
    return graph, {
        name.split(".")[0] for name, node in graph.nodes.items()
        if node.path is not None and site in node.path.parents}


class TestScan:
    def _hard(self, code, is_main=False):
        return scan(ast.parse(code), None, is_main=is_main).hard

    def test_code_that_always_runs(self):
        assert self._hard(
            "import a\n"
            "class C:\n    import b\n"
            "if True:\n    import c\n"
            "try:\n    import d\nfinally:\n    import e\n"
            "try:\n    import f\nexcept KeyError:\n    pass\n"
            "with catch_warnings():\n    import g\n"
        ) == set("abcdefg")

    def test_code_that_may_not_run(self):
        found = scan(ast.parse(
            "def f():\n    import a\n"
            "try:\n    import b\nexcept ImportError:\n    import c\n"
            "if x:\n    import d\n"
            "with suppress(ImportError):\n    import e\n"
        ), None)
        assert found.hard == set()
        assert found.tolerant == set("abcde")

    def test_code_that_never_runs(self):
        code = (
            "import sys\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n    import a\n"
            "if sys.version_info < (3, 0):\n    import b\n"
            "if sys.platform == 'plan9':\n    import c\n"
            "if __name__ == '__main__':\n    import d\n"
        )
        library = scan(ast.parse(code), None, is_main=False)
        assert not {"a", "b", "c", "d"} & (library.strict | library.tolerant)
        assert "d" in scan(ast.parse(code), None, is_main=True).tolerant

    def test_import_by_name(self):
        found = scan(ast.parse(
            "import importlib\n"
            "importlib.import_module('a.b')\n"
            "importlib.import_module('.c', 'pkg')\n"
            "importlib.import_module('..d', package='pkg.sub')\n"
            "__import__('e')\n"
            "importlib.import_module(name)\n"
        ), None)
        assert found.tolerant >= {"a.b", "pkg.c", "pkg.d", "e"}
        assert found.unknown == [(6, "")]

    @pytest.mark.parametrize("name, package", [
        ("f'plugins.{x}'", "plugins"), ("f'a.b._{x}'", "a.b"),
        ("'plugins.' + x", "plugins"), ("f'{x}.y'", ""), ("x", ""),
        ("f'plugin_{x}'", ""),
    ])
    def test_package_of_a_computed_name(self, name, package):
        found = scan(ast.parse(f"import_module({name})\n"), None)
        assert found.unknown == [(1, package)]


class TestRequirements:
    def test_markers(self, site):
        _install(site, "a", ["a.py"], [
            "always>=1",
            "Here_It.Is; sys_platform == '%s'" % sys.platform,
            "elsewhere; sys_platform == 'plan9'",
            # pyscreeze does not list Pillow for the newest Python versions.
            "old; python_version == '3.1'",
            "feature; extra == 'more'",
            "tool; extra == 'dev'",
        ])
        package = PackageIndex([site]).find("A")
        assert {n for n, _ in package.requirements()} == {"always", "here-it-is", "old"}
        assert package.offered_extras == {"feature"}

    def test_extras_of_requirements(self, site):
        _install(site, "a", ["a.py"], ["b[net]"])
        _install(site, "b", ["b.py"], ["c; extra == 'net'", "d; extra == 'gui'"])
        _install(site, "c", ["c.py"], ["a"])
        index = PackageIndex([site])
        assert index.needs(index.find("a")) == {"a", "b", "c"}

    def test_owner_in_a_shared_folder(self, site):
        _install(site, "one", ["ns/one.py"])
        _install(site, "two", ["ns/two.py"])
        index = PackageIndex([site.parent, site])
        assert index.owner(site / "ns" / "two.py").name == "two"
        assert index.owner(site / "other.py") is None

    def test_project_lists(self, tmp_path):
        _write(tmp_path, {
            "requirements.txt": "# x\nFoo_Bar>=1\n-r other.txt\nbaz[x]==2\n",
            "pyproject.toml": "[project]\ndependencies = ['qux']\n",
        })
        found = project_requirements([tmp_path])
        assert found - {"qux"} == {"foo-bar", "baz"}
        # Python has a TOML reader since 3.11.
        assert "qux" in found or sys.version_info < (3, 11)

    def test_signature_changes_with_an_installation(self, site):
        before = installed_signature([site])
        _install(site, "a", ["a.py"])
        assert installed_signature([site]) != before


class TestShipped:
    def test_required_package_is_followed_everywhere(self, tmp_path, site):
        _add(site, "lib", "def f():\n    import dep\n", ["dep"])
        _add(site, "dep", "")
        assert _shipped(tmp_path, site, "import lib\n")[1] == {"lib", "dep"}

    def test_undeclared_but_needed_package(self, tmp_path, site):
        _add(site, "lib", "import dep\n")
        _add(site, "dep", "")
        assert _shipped(tmp_path, site, "import lib\n")[1] == {"lib", "dep"}

    def test_needed_only_by_an_optional_part(self, tmp_path, site):
        _add(site, "lib", "def f():\n    from . import extra\n",
             files={"extra.py": "import heavy\n"})
        _add(site, "heavy", "")
        graph, tops = _shipped(tmp_path, site, "import lib\n")
        assert tops == {"lib"} and "lib.extra" in graph.nodes
        assert graph.left_out == {"heavy": ["lib"]}
        # The project needs that part after all.
        _, tops = _shipped(tmp_path, site, "import lib\nimport lib.extra\n")
        assert tops == {"lib", "heavy"}

    @pytest.mark.parametrize("code", [
        "import lib, heavy\n",
        "import lib\ndef f():\n    import heavy\n",
        "import lib\nlib.read(engine='heavy')\n",
    ])
    def test_package_the_project_works_with(self, tmp_path, site, code):
        _add(site, "lib", "def f():\n    import heavy.part\n")
        _add(site, "heavy", "", files={"part.py": ""})
        graph, _ = _shipped(tmp_path, site, code)
        assert "heavy.part" in graph.nodes

    def test_name_in_a_list_is_not_a_use(self, tmp_path, site):
        _add(site, "lib", "def f():\n    import heavy\n")
        _add(site, "heavy", "")
        code = "import lib\nknown = ['heavy']\nif lib.x == 'heavy':\n    pass\n"
        assert _shipped(tmp_path, site, code)[1] == {"lib"}

    def test_optional_use_of_a_package_shipped_anyway(self, tmp_path, site):
        """`a` is scanned before `z` brings in `heavy`."""
        for first, second in (("a", "z"), ("z", "a")):
            _add(site, first, "def f():\n    import heavy.part\n")
            _add(site, second, "import heavy\n")
            _add(site, "heavy", "", files={"part.py": ""})
            graph, _ = _shipped(tmp_path, site, "import a, z\n")
            assert "heavy.part" in graph.nodes
            assert not graph.left_out

    def test_small_extra_of_a_direct_import(self, tmp_path, site):
        lib = "def f():\n    import mail\n"
        _add(site, "lib", lib, ["mail; extra == 'email'"])
        _add(site, "mail", "")
        assert _shipped(tmp_path, site, "import lib\n")[1] == {"lib", "mail"}
        (site / "mail-1.0.dist-info" / "RECORD").write_text(
            "mail/__init__.py,,90000000\n", encoding="utf-8")
        assert _shipped(tmp_path, site, "import lib\n")[1] == {"lib"}

    def test_module_without_metadata_is_followed(self, tmp_path, site):
        _write(site, {"mine.py": "def f():\n    import psutil\n"})
        _add(site, "psutil", "")
        assert _shipped(tmp_path, site, "import mine\n")[1] == {"mine", "psutil"}

    def test_import_by_name(self, tmp_path, site):
        _add(site, "plug", "")
        graph, tops = _shipped(
            tmp_path, site,
            "from importlib import import_module\nimport_module('plug')\n"
            "import_module(input())\n")
        assert "plug" in tops
        assert graph.unknown_imports == ["app.py:3"]

    def test_two_packages_in_one_folder(self, tmp_path, site):
        _write(site, {"game/__init__.py": "def f():\n    from . import new\n",
                      "game/new.py": ""})
        _install(site, "game", ["game/__init__.py"])
        _install(site, "game_ce", ["game/__init__.py", "game/new.py"])
        graph, _ = _shipped(tmp_path, site, "import game\n")
        assert "game.new" in graph.nodes and not graph.left_out

    def test_library_that_computes_names(self, tmp_path, site):
        _add(site, "lib", "from .core import load\n", files={
            "core/__init__.py": "def load(n):\n    __import__('lib.core.' + n)\n",
            "core/one.py": "", "core/sub/two.py": "", "core/sub/__init__.py": "",
            "core/tests/t.py": "", "other.py": ""})
        graph, _ = _shipped(tmp_path, site, "import lib\n")
        assert {"lib.core.one", "lib.core.sub.two"} <= set(graph.nodes)
        assert not {"lib.other", "lib.core.tests.t"} & set(graph.nodes)
        assert not graph.unknown_imports

    def test_computed_name_with_a_known_package(self, tmp_path, site):
        _add(site, "lib", "from .core import load\n", files={
            "core/__init__.py": "def load(n):\n    __import__(f'lib.back._{n}')\n",
            "back/__init__.py": "", "back/_one.py": ""})
        _write(tmp_path / "app", {"plugins/one.py": "import json\n"})
        graph, _ = _shipped(
            tmp_path, site, "import lib\n__import__(f'plugins.{input()}')\n")
        assert {"lib.back._one", "plugins.one", "plugins", "json"} <= set(graph.nodes)
        assert not graph.unknown_imports

    def test_include(self, tmp_path, site):
        _add(site, "lib", "def f():\n    import heavy.part\n")
        _add(site, "heavy", "", files={"part.py": ""})
        graph, _ = _shipped(tmp_path, site, "import lib\n", add_libs=["heavy"])
        assert "heavy.part" in graph.nodes
        graph = _collect(tmp_path / "app", "app.py", sys_dirs=[site], add_libs=["nope"])
        assert [e.name for e in graph.errors] == ["nope"]

    def test_parent_package_is_scanned(self, tmp_path, site):
        _add(site, "lib", "import dep\n", files={"sub.py": ""})
        _add(site, "dep", "")
        assert "dep" in _shipped(tmp_path, site, "from lib.sub import x\n")[1]

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows file names")
    def test_modules_loaded_by_binaries(self, tmp_path, site):
        _write(site, {
            "enc/__init__.py": "from . import md\n",
            "enc/md" + EXTENSION_SUFFIXES[0]: b"",
            "enc/md.py": "import helper\n",
            "abc123__mypyc" + EXTENSION_SUFFIXES[0]: b"",
            "helper.py": "",
            "rust/__init__.py": "from . import _rust\n",
            "rust/_rust.pyd": b"",
        })
        _install(site, "enc", ["enc/__init__.py", "enc/md.py",
                               "abc123__mypyc" + EXTENSION_SUFFIXES[0]])
        _install(site, "rust", ["rust/__init__.py", "rust/_rust.pyd"], ["ffi"])
        _add(site, "ffi", "")
        assert _shipped(tmp_path, site, "import enc, rust\n")[1] == {
            "enc", "abc123__mypyc", "helper", "rust", "ffi"}

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows file names")
    @pytest.mark.parametrize("file, content", [
        ("_fast.cp38-win_amd64.pyd", b""), ("_fast.pyd", b"..PYTHON38.dll.."),
    ])
    def test_extension_for_another_python(self, tmp_path, site, file, content):
        _write(site, {
            "lib/__init__.py": "from ._fast import x\n", f"lib/{file}": content,
            "soft/__init__.py": "try:\n    from ._fast import x\n"
                                "except ImportError:\n    pass\n",
            f"soft/{file}": content,
            "rust/__init__.py": "from . import _rust\n", "rust/_rust.pyd": b"python3.dll",
            file.replace("_fast", "_ffi"): content,
        })
        _install(site, "lib", ["lib/__init__.py", f"lib/{file}"])
        _install(site, "soft", ["soft/__init__.py", f"soft/{file}"])
        _install(site, "rust", ["rust/__init__.py", "rust/_rust.pyd"], ["ffi"])
        _install(site, "ffi", [file.replace("_fast", "_ffi")])
        assert "soft._fast" not in _shipped(tmp_path, site, "import soft\n")[0].nodes
        for library, missing in (("lib", "lib._fast"), ("rust", "_ffi")):
            _write(tmp_path / "app", {"app.py": f"import {library}\n"})
            graph = _collect(tmp_path / "app", "app.py", sys_dirs=[site])
            assert [e.name for e in graph.errors] == [missing]
            assert "is for another Python" in graph.errors[0].reason
            assert graph.errors[0].requirement == f"{missing.split('.')[0].strip('_')}==1.0"

    def test_names_and_versions(self, tmp_path, site):
        _add(site, "lib", "")
        _add(site, "asked", "")
        _add(site, "other", "")
        graph, _ = _shipped(
            tmp_path, site,
            "import lib\nfrom importlib.metadata import version\nversion('asked')\n")
        assert [p.name for p in graph.packages] == ["asked", "lib"]

    def test_plugins_of_the_package_itself(self, tmp_path, site):
        _add(site, "ring", "", files={"win.py": "", "cli.py": ""}, entry_points=(
            "[console_scripts]\nring = ring.cli:main\n"
            "[ring.backends]\nwin = ring.win\n"))
        graph, _ = _shipped(tmp_path, site, "import ring\n")
        assert "ring.win" in graph.nodes and "ring.cli" not in graph.nodes
        assert graph.packages[0].entry_points_of(graph.nodes) == (
            "[ring.backends]\nwin = ring.win")

    def test_parent_package_of_the_library_is_scanned(self, tmp_path, site):
        _add(site, "lib", "def f():\n    import asyncio.coroutines\n")
        graph, _ = _shipped(tmp_path, site, "import lib\n")
        assert "asyncio.events" in graph.nodes

    def test_frozen_modules_are_not_missing(self, tmp_path, site):
        _shipped(tmp_path, site, "import zipimport\n")
