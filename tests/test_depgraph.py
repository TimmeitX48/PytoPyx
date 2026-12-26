from __future__ import annotations

import sys
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path

import pytest

from pytopyx.depgraph import DependencyGraph


def _write(root: Path, files: dict) -> Path:
    """Write {rel_path: text_or_bytes} under root, returning root."""
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):
            p.write_bytes(data)
        else:
            p.write_text(data, encoding="utf-8")
    return root


def _install(site: Path, name: str, files: list, requires=(), entry_points="") -> Path:
    """Write the ``dist-info`` pip would leave for a package with *files*."""
    info = site / f"{name}-1.0.dist-info"
    lines = ["Metadata-Version: 2.1", f"Name: {name}", "Version: 1.0"]
    lines += [f"Requires-Dist: {r}" for r in requires]
    _write(info, {
        "METADATA": "\n".join(lines) + "\n",
        "RECORD": "".join(f"{f},,100\n" for f in files),
        "entry_points.txt": entry_points,
    })
    return info


def _collect(root: Path, entry: str, sys_dirs=None, project_dirs=None, **kw):
    g = DependencyGraph(project_dirs=project_dirs, sys_dirs=sys_dirs)
    return g.collect([root / entry], **kw)


# ------------------------------------------------------------------
# Local chain (entry -> lib1 -> lib2)
# ------------------------------------------------------------------

def test_local_chain_collected(tmp_path):
    _write(tmp_path, {
        "app.py": "import lib1\n",
        "lib1.py": "import lib2\n",
        "lib2.py": "x = 1\n",
    })
    g = _collect(tmp_path, "app.py")
    names = {n.name for n in g.locals}
    assert {"app", "lib1", "lib2"} <= names
    assert not g.errors


def test_local_chain_no_recursion_on_cycle(tmp_path):
    _write(tmp_path, {
        "cycle_a.py": "import cycle_b\n",
        "cycle_b.py": "import cycle_a\n",
    })
    g = _collect(tmp_path, "cycle_a.py")
    # Both are local, cycle does not infinite-loop, no *unresolved* error.
    names = {n.name for n in g.locals}
    assert {"cycle_a", "cycle_b"} <= names
    assert not g.errors


# ------------------------------------------------------------------
# Packages (folder with __init__.py) reproduce dotted structure
# ------------------------------------------------------------------

def test_package_submodule_resolved(tmp_path):
    _write(tmp_path, {
        "app.py": "import pkg.sub.deep\n",
        "pkg/__init__.py": "",
        "pkg/sub/__init__.py": "",
        "pkg/sub/deep.py": "y = 2\n",
    })
    g = _collect(tmp_path, "app.py")
    assert "pkg.sub.deep" in g.nodes
    node = g.nodes["pkg.sub.deep"]
    assert node.kind == "local"
    assert node.pure_python
    # Resolves to the actual .py file so directory structure is reproducible.
    assert node.path == tmp_path / "pkg" / "sub" / "deep.py"


def test_package_root_init_used(tmp_path):
    _write(tmp_path, {
        "app.py": "import pkg\n",
        "pkg/__init__.py": "VALUE = 1\n",
    })
    g = _collect(tmp_path, "app.py")
    assert "pkg" in g.nodes
    assert g.nodes["pkg"].path == tmp_path / "pkg" / "__init__.py"


def test_relative_import_within_package(tmp_path):
    _write(tmp_path, {
        "pkg/user.py": "from .helpers import compute\n",
        "pkg/__init__.py": "",
        "pkg/helpers.py": "def compute():\n    return 1\n",
    })
    g = _collect(tmp_path, "pkg/user.py")
    assert "pkg.helpers" in g.nodes
    assert g.nodes["pkg.helpers"].kind == "local"


def test_local_package_parents_embedded(tmp_path):
    # A dotted local module (src.main) requires its parent package (src) to
    # be embeddable too, otherwise Python's parent lookup fails at runtime.
    _write(tmp_path, {
        "run.py": "from src.main import main\n",
        "src/__init__.py": "",
        "src/main.py": "from .api import Api\n",
        "src/api.py": "",
    })
    g = _collect(tmp_path, "run.py")
    names = {n.name for n in g.locals}
    assert {"run", "src", "src.main", "src.api"} <= names
    assert g.nodes["src"].path == tmp_path / "src" / "__init__.py"
    assert g.nodes["src"].kind == "local"
    assert not g.errors


# ------------------------------------------------------------------
# Unresolved imports -> errors
# ------------------------------------------------------------------

def test_nonexistent_import_is_error(tmp_path):
    _write(tmp_path, {"app.py": "import missing_thing\n"})
    g = _collect(tmp_path, "app.py")
    assert [e.name for e in g.errors] == ["missing_thing"]


# ------------------------------------------------------------------
# stdlib / third-party via injected sys_dirs
# ------------------------------------------------------------------

@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_pure_and_extension_libs_classified(tmp_path):
    # Fake an install tree: a pure package and a C-extension module.
    site = tmp_path / "site"
    _write(site, {
        "purepkg/__init__.py": "import purepkg.sub\n",
        "purepkg/sub.py": "",
    })
    _ = _write(tmp_path, {"app.py": "import purepkg\nimport _native\n"})
    # Fake C-extension file.
    (site / "_native.pyd").write_bytes(b"MZ")
    g = _collect(tmp_path, "app.py", sys_dirs=[site])

    pure = g.nodes.get("purepkg.sub")
    assert pure is not None
    assert pure.pure_python
    assert pure.path == site / "purepkg" / "sub.py"

    native = g.nodes.get("_native")
    assert native is not None
    assert native.kind != "local"
    assert not native.pure_python
    assert native.path == site / "_native.pyd"


def test_third_party_pure_package_walked_transitively(tmp_path):
    # flask-like: app -> flask -> (its own dep) werkzeug
    site = tmp_path / "site"
    _write(site, {
        "flask/__init__.py": "import werkzeug\n",
        "werkzeug/__init__.py": "",
    })
    _write(tmp_path, {"app.py": "import flask\n"})
    g = _collect(tmp_path, "app.py", sys_dirs=[site])
    assert "flask" in g.nodes
    assert "werkzeug" in g.nodes
    assert g.nodes["werkzeug"].kind != "local"
    assert not g.errors


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_graph_collections_split(tmp_path):
    site = tmp_path / "site"
    _write(site, {"pure/__init__.py": "", "_ext.pyd": b"MZ"})
    _write(tmp_path, {"app.py": "import pure\nimport _ext\n"})
    g = _collect(tmp_path, "app.py", sys_dirs=[site])
    assert [n.name for n in g.locals] == ["app"]
    assert [n.name for n in g.ext_libs] == ["_ext"]
    assert [n.name for n in g.pure_libs] == ["pure"]


def test_lazy_imports_of_pure_libs_are_collected(tmp_path):
    # A third-party package that only pulls in a heavy dependency from inside
    # a function body (pythonnet/clr_loader style) must still ship it.
    site = tmp_path / "site"
    _write(site, {
        "lazy/__init__.py": "",
        "lazy/lazy.py": "def setup():\n    import heavy\n    return heavy.x\n",
        "heavy/__init__.py": "x = 1\n",
    })
    _write(tmp_path, {"app.py": "import lazy.lazy\n"})
    g = _collect(tmp_path, "app.py", sys_dirs=[site])
    assert "heavy" in g.nodes
    assert not g.errors


def test_unresolvable_lazy_import_is_skipped_not_error(tmp_path):
    # A lazy/optional import that does not exist on disk must not fail the
    # build (e.g. platform-specific backends in pywebview).
    site = tmp_path / "site"
    _write(site, {
        "lazy/__init__.py": "",
        "lazy/lazy.py": (
            "def widget():\n"
            "    try:\n"
            "        import platform_specific_thing\n"
            "    except ImportError:\n"
            "        raise\n"
        ),
    })
    _write(tmp_path, {"app.py": "import lazy.lazy\n"})
    g = _collect(tmp_path, "app.py", sys_dirs=[site])
    assert not g.errors


def test_top_level_unresolvable_import_of_lazy_module_is_skipped(tmp_path):
    # A module reached only lazily may itself import platform modules at the
    # top level (pywebview winforms imports the .NET namespaces); those must
    # be treated as optional, not hard errors.
    site = tmp_path / "site"
    _write(site, {
        "pkg/__init__.py": "",
        "pkg/backend.py": "import System\nimport WindowsForms\n",
        "pkg/use.py": "def pick():\n    from pkg import backend\n",
    })
    _write(tmp_path, {"app.py": "import pkg.use\n"})
    g = _collect(tmp_path, "app.py", sys_dirs=[site])
    assert not g.errors


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_abi_tagged_c_extension_found(tmp_path):
    site = tmp_path / "site"
    site.mkdir(parents=True, exist_ok=True)
    (site / f"_native{EXTENSION_SUFFIXES[0]}").write_bytes(b"MZ")
    _write(tmp_path, {"app.py": "import _native\n"})
    g = _collect(tmp_path, "app.py", sys_dirs=[site])
    ext = g.nodes.get("_native")
    assert ext is not None
    assert ext.kind != "local"
    assert not ext.pure_python
    assert ext.path.name == "_native" + EXTENSION_SUFFIXES[0]


# ------------------------------------------------------------------
# Skip engine (--skip-libs, test trees, webview platform prune, anti-bloat)
# ------------------------------------------------------------------

class TestSkips:
    def test_skip_libs_prunes_and_stops_expansion(self, tmp_path):
        site = tmp_path / "site"
        _write(site, {
            "flask/__init__.py": "import werkzeug\n",
            "werkzeug/__init__.py": "",
        })
        _write(tmp_path, {"app.py": "import flask\n"})
        g = _collect(
            tmp_path, "app.py", sys_dirs=[site], skip_libs=("flask",)
        )
        assert "flask" not in g.nodes
        assert "werkzeug" not in g.nodes
        assert ("flask", "excluded via --skip-libs", "app") in g.skips

    def test_skip_libs_silences_a_missing_module(self, tmp_path):
        # The "unresolvable imports" error itself suggests this flag.
        (tmp_path / "app.py").write_text("import not_here_xyz\n", encoding="utf-8")
        assert _collect(tmp_path, "app.py").errors
        g = _collect(tmp_path, "app.py", skip_libs=("not_here_xyz",))
        assert not g.errors
        assert g.skips[0][0] == "not_here_xyz"

    def test_skip_libs_matches_nested_members(self, tmp_path):
        site = tmp_path / "site"
        _write(site, {
            "pkg/__init__.py": "import pkg.sub\n",
            "pkg/sub.py": "import heavy\n",
            "heavy/__init__.py": "",
        })
        _write(tmp_path, {"app.py": "import pkg\n"})
        g = _collect(tmp_path, "app.py", sys_dirs=[site], skip_libs=("pkg.sub",))
        assert "pkg" in g.nodes  # package root not matched by "pkg.sub"
        assert "pkg.sub" not in g.nodes
        assert "heavy" not in g.nodes

    def test_local_modules_never_pruned(self, tmp_path):
        _write(tmp_path, {
            "mylib/__init__.py": "VALUE = 1\n",
            "app.py": "import mylib\n",
        })
        g = _collect(tmp_path, "app.py", skip_libs=("mylib",))
        assert "mylib" in g.nodes
        assert g.nodes["mylib"].kind == "local"

    def test_test_trees_pruned(self, tmp_path):
        site = tmp_path / "site"
        _write(site, {
            "heavy/__init__.py": "",
            "heavy/tests/__init__.py": "",
            "heavy/tests/helper.py": "x = 1\n",
        })
        _write(tmp_path, {"app.py": "import heavy.tests.helper\n"})
        g = _collect(tmp_path, "app.py", sys_dirs=[site])
        assert "heavy.tests.helper" not in g.nodes
        assert any(n == "heavy.tests.helper" and r == "test/tests tree"
                   for n, r, _ in g.skips)

    def test_test_trees_can_be_disabled(self, tmp_path):
        site = tmp_path / "site"
        _write(site, {
            "heavy/__init__.py": "",
            "heavy/tests/__init__.py": "",
            "heavy/tests/helper.py": "x = 1\n",
        })
        _write(tmp_path, {"app.py": "import heavy.tests.helper\n"})
        g = _collect(
            tmp_path, "app.py", sys_dirs=[site], skip_test_trees=False
        )
        assert "heavy.tests.helper" in g.nodes

    def test_webview_platforms_pruned_for_foreign_backends(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        site = tmp_path / "site"
        _write(site, {
            "webview/__init__.py": "",
            "webview/platforms/__init__.py": "",
            "webview/platforms/qt.py": "import PyQt5  # heavy!\n",
            "webview/platforms/winforms.py": "x = 1\n",
        })
        _write(tmp_path, {
            "app.py": "import webview.platforms.qt\nimport webview.platforms.winforms\n",
        })
        g = _collect(tmp_path, "app.py", sys_dirs=[site])
        assert "webview.platforms.qt" not in g.nodes
        assert any(
            n == "webview.platforms.qt" and "not used on" in r
            for n, r, _ in g.skips
        )
        assert "webview.platforms.winforms" in g.nodes

    def test_optional_integrations_of_a_library(self, tmp_path):
        """Pillow supports IPython and Qt; having them installed must not add
        them to a program that only shows pictures."""
        site = tmp_path / "site-packages"
        _write(site, {
            "PIL/__init__.py": "",
            "PIL/Image.py": "def show():\n    from . import ImageShow, ImageQt\n",
            "PIL/ImageShow.py": "try:\n    from IPython.display import display\n"
                                "except ImportError:\n    pass\n",
            "PIL/ImageQt.py": "try:\n    from PySide6.QtCore import QBuffer\n"
                              "except ImportError:\n    pass\n",
            "IPython/__init__.py": "",
            "IPython/display.py": "import jedi\n",
            "jedi.py": "",
            "PySide6/__init__.py": "",
            "PySide6/QtCore.py": "",
            "widgets.py": "from IPython.display import display\n",
        })
        _install(site, "pillow", ["PIL/__init__.py"])
        _install(site, "ipython", ["IPython/__init__.py"])
        _install(site, "pyside6", ["PySide6/__init__.py"])
        _write(tmp_path, {
            "a.py": "from PIL import Image\n",
            "b.py": "from PIL import Image\nfrom PySide6 import QtCore\n",
            "c.py": "import widgets\n",
        })

        def tops(entry):
            g = _collect(tmp_path, entry, sys_dirs=[site])
            assert not g.errors
            return {name.split(".")[0] for name in g.nodes}

        assert tops("a.py") == {"a", "PIL"}
        assert tops("b.py") == {"b", "PIL", "PySide6"}
        assert {"IPython", "jedi"} <= tops("c.py")

    def test_undeclared_lazy_import_is_left_out(self, tmp_path):
        site = tmp_path / "site"
        _write(site, {
            "bottle/__init__.py": "def serve():\n    import gevent\n",
            "gevent/__init__.py": "",
        })
        _install(site, "bottle", ["bottle/__init__.py"])
        _install(site, "gevent", ["gevent/__init__.py"])
        _write(tmp_path, {"app.py": "import bottle\n"})
        g = _collect(tmp_path, "app.py", sys_dirs=[site])
        assert "gevent" not in g.nodes
        assert any(
            n == "gevent" and r == "optional for bottle" for n, r, _ in g.skips
        )
        assert g.left_out == {"gevent": ["bottle"]}

    def test_hard_import_of_anti_bloat_still_ships(self, tmp_path):
        site = tmp_path / "site"
        _write(site, {
            "gevent/__init__.py": "",
            "bottle/__init__.py": "def serve():\n    import gevent\n",
        })
        _write(tmp_path, {"app.py": "import gevent\nimport bottle\n"})
        g = _collect(tmp_path, "app.py", sys_dirs=[site])
        assert "gevent" in g.nodes


# ------------------------------------------------------------------
# to_manifest — JSON-friendly snapshot
# ------------------------------------------------------------------

def test_to_manifest_modules_errors_skips(tmp_path):
    _write(tmp_path, {
        "app.py": "import json\nimport ghost\n",
    })
    g = _collect(tmp_path, "app.py")
    m = g.to_manifest()
    names = [mod["name"] for mod in m["modules"]]
    assert "json" in names
    assert "app" in names
    mod = next(mod for mod in m["modules"] if mod["name"] == "app")
    assert "json" in mod["tolerant_imports"] or "json" in mod["strict_imports"]
    assert isinstance(m["errors"], list)
    assert isinstance(m["skips"], list)
    assert isinstance(m["created_inits"], list)


def test_to_manifest_created_inits_reflects_auto_init(tmp_path):
    # pkg has a directory with .py files but no __init__.py — should be
    # auto-created by the PEP-420 fixup when the app imports pkg.mod.
    _write(tmp_path, {
        "app.py": "import pkg.sub\n",
        "pkg/sub/mod.py": "x = 1\n",
    })
    g = _collect(tmp_path, "app.py")
    m = g.to_manifest()
    assert len(m["created_inits"]) > 0
    assert any("__init__.py" in it for it in m["created_inits"])


# ------------------------------------------------------------------
# Auto-create __init__.py for PEP-420 directories
# ------------------------------------------------------------------

def test_auto_init_created_when_missing(tmp_path):
    _write(tmp_path, {
        "app.py": "import pkg.sub.mod\n",
        "pkg/sub/mod.py": "val = 99\n",
    })
    g = _collect(tmp_path, "app.py")
    assert "pkg.sub.mod" in g.nodes
    assert len(g.created_inits) == 2  # pkg/__init__.py and pkg/sub/__init__.py
    assert all(p.exists() for p in g.created_inits)


def test_auto_init_not_created_for_empty_dir(tmp_path):
    _write(tmp_path, {
        "app.py": "import empty_pkg\n",
    })
    (tmp_path / "empty_pkg").mkdir()
    g = _collect(tmp_path, "app.py")
    assert "empty_pkg" not in g.nodes
    assert len(g.created_inits) == 0


def test_auto_init_not_created_when_present(tmp_path):
    _write(tmp_path, {
        "app.py": "import pkg\n",
        "pkg/__init__.py": "ok = True\n",
        "pkg/mod.py": "x = 1\n",
    })
    g = _collect(tmp_path, "app.py")
    assert len(g.created_inits) == 0


def test_class_named_like_its_module(tmp_path):
    """``from widgets import Mole`` is the class, not ``widgets/mole.py`` again."""
    _write(tmp_path, {
        "app.py": "from widgets import Mole\nfrom shapes import Square\n",
        "widgets/__init__.py": "from .mole import Mole\n",
        "widgets/mole.py": "class Mole:\n    pass\n",
    })
    libs = _write(tmp_path / "site", {
        "shapes/__init__.py": "from .square import Square\n",
        "shapes/square.py": "class Square:\n    pass\n",
    })
    g = _collect(tmp_path, "app.py", sys_dirs=[libs], project_dirs=[tmp_path])
    names = {n.name for n in g.nodes.values()}
    assert {"widgets.mole", "shapes.square"} <= names
    assert not {"widgets.Mole", "shapes.Square"} & names


def test_relative_import_of_a_package_attribute_is_not_an_error(tmp_path):
    """``from . import VERSION`` takes a value from ``__init__``; a name that
    neither the package nor the folder has is still reported."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "VERSION = 1\nclass Thing: pass\n", encoding="utf-8")
    (pkg / "good.py").write_text(
        "from . import VERSION, Thing\n", encoding="utf-8")
    (pkg / "bad.py").write_text("from . import nowhere\n", encoding="utf-8")
    main = tmp_path / "main.py"
    main.write_text("import pkg.good\n", encoding="utf-8")
    assert DependencyGraph([tmp_path]).collect([main]).errors == []
    main.write_text("import pkg.bad\n", encoding="utf-8")
    errors = DependencyGraph([tmp_path]).collect([main]).errors
    assert [e.name for e in errors] == ["pkg.nowhere"]


def _tree(root: Path, **files: str) -> None:
    for name, text in files.items():
        path = root / (name.replace("__", "/") + ".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_listed_sources_keep_their_package(tmp_path):
    _tree(tmp_path, app="", game__settings="", ui__settings="")
    (tmp_path / "game" / "__init__.py").write_text("")
    paths = [tmp_path / p for p in (
        "app.py", "game/__init__.py", "game/settings.py", "ui/settings.py")]
    g = DependencyGraph().collect(paths)
    assert set(g.nodes) == {"app", "game", "game.settings", "ui.settings"}


def test_source_in_a_subfolder_is_found_by_its_bare_name(tmp_path):
    _tree(tmp_path, app="import helpers\n", lib__helpers="")
    g = DependencyGraph().collect([tmp_path / "app.py", tmp_path / "lib/helpers.py"])
    assert g.errors == []
    assert "helpers" in g.nodes


def test_lazy_imports_of_the_project_are_collected(tmp_path):
    site = tmp_path / "site"
    _tree(site, numpy="")
    _tree(tmp_path / "p", app="def f():\n    import late, numpy, absent\n", late="")
    g = DependencyGraph([tmp_path / "p"], [site]).collect([tmp_path / "p" / "app.py"])
    assert g.errors == []
    assert {"late", "numpy"} <= set(g.nodes)


def test_module_reached_lazily_and_directly_has_to_resolve(tmp_path):
    _tree(tmp_path, app="import a, b\n", a="def f():\n    import c\n",
          b="def f():\n    import c\n", c="import absent_xyz\n")
    assert DependencyGraph([tmp_path]).collect([tmp_path / "app.py"]).errors == []
    for direct in ("a", "b"):
        _tree(tmp_path, **{direct: "import c\n"})
        errors = DependencyGraph([tmp_path]).collect([tmp_path / "app.py"]).errors
        assert [e.name for e in errors] == ["absent_xyz"]
        _tree(tmp_path, **{direct: "def f():\n    import c\n"})


def test_extra_modules_may_be_broken(tmp_path):
    _tree(tmp_path, app="", plug__a="import absent_xyz\n", plug__b="print 1\n")
    g = DependencyGraph([tmp_path]).collect(
        [tmp_path / "app.py"], extra=[tmp_path / "plug/a.py", tmp_path / "plug/b.py"])
    assert g.errors == []
    assert set(g.nodes) == {"app", "plug.a"}
    assert g.nodes["plug.a"].extra
