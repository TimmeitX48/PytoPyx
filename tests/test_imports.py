import ast
from pathlib import Path

from pytopyx.imports import ModuleResolver
from pytopyx.translator import Translator

SAMPLES = Path(__file__).parent / "samples" / "imports"


def _resolve(fname: str) -> ModuleResolver:
    path = SAMPLES / fname
    return ModuleResolver(path).collect(ast.parse(path.read_text(encoding="utf-8")))


def test_local_module_resolved():
    r = _resolve("use_helpers.py")
    assert r.modules["helpers"].kind == "local"
    assert r.modules["helpers"].path == SAMPLES / "helpers.py"


def test_local_attr_tracks_parent():
    r = _resolve("use_helpers.py")
    assert r.modules["compute"].kind == "local_attr"
    assert r.modules["compute"].parent_realname == "helpers"


def test_from_import_signature():
    r = _resolve("use_helpers.py")
    ret, args = r.local_function_signature("compute", "compute")
    assert ret == "double"
    assert args == {"a": "double", "b": "double"}


def test_numpy_alias_module():
    r = _resolve("from_numpy.py")
    assert r.is_numpy_module("np")
    assert r.is_numpy_module("zeros")


def test_numpy_direct_names():
    r = _resolve("from_numpy.py")
    assert r.numpy_direct == {"zeros": "zeros", "ones": "ones"}


def test_unknown_module_skipped():
    path = SAMPLES / "use_helpers.py"
    r = ModuleResolver(path)
    r.collect(ast.parse("import pygame\nimport somelib.core\n", filename="x.py"))
    assert r.modules["pygame"].kind == "unknown"
    assert r.modules["somelib.core"].kind == "unknown"


def test_missing_local_file_is_unknown(tmp_path):
    py = tmp_path / "main.py"
    py.write_text("import missing_local\n", encoding="utf-8")
    r = ModuleResolver(py).collect(ast.parse(py.read_text(), filename=str(py)))
    assert r.modules["missing_local"].kind == "unknown"


def test_stdlib_no_disk():
    r = ModuleResolver(SAMPLES / "x.py")
    r.collect(ast.parse("import math\nimport os\n", filename="x.py"))
    assert r.modules["math"].kind == "stdlib"
    assert r.modules["os"].kind == "stdlib"


def test_translate_use_helpers_infers():
    t = Translator()
    t.translate(SAMPLES / "use_helpers.py")
    src = t.result_source
    # The C function returns a double, so its result is one.
    assert "cdef double total" in src


def test_translate_from_numpy_infers():
    t = Translator()
    t.translate(SAMPLES / "from_numpy.py")
    src = t.result_source
    # Returned arrays stay ndarrays.
    assert "arr = zeros(n)" in src
    assert "arr = np.ones((n, m))" in src
    assert "cdef" not in src


# ------------------------------------------------------------------
# Dotted package paths (pkg.sub)
# ------------------------------------------------------------------

def test_dotted_package_resolved():
    """from pkg import init_val -> pkg is found via pkg/__init__.py."""
    r = _resolve("rel_user.py")
    assert r.modules["init_val"].kind == "local_attr"
    assert r.modules["init_val"].parent_realname == "pkg"
    mod = r.modules["pkg"]
    assert mod.kind == "local"
    assert mod.path == SAMPLES / "pkg" / "__init__.py"


def test_dotted_submodule_resolved():
    """from pkg.helpers import compute -> pkg/helpers.py found."""
    r = _resolve("rel_user.py")
    assert r.modules["compute"].kind == "local_attr"
    assert r.modules["compute"].parent_realname == "pkg.helpers"


def test_dotted_function_signature():
    """Signature from a dotted submodule is correctly inferred."""
    r = _resolve("rel_user.py")
    ret, args = r.local_function_signature("compute", "compute")
    assert ret == "double"
    assert args == {"a": "double", "b": "double"}


def test_dotted_init_function_signature():
    """Signature from pkg/__init__.py."""
    r = _resolve("rel_user.py")
    ret, _ = r.local_function_signature("init_val", "init_val")
    assert ret == "int"


def test_translate_rel_user_infers():
    """Full translate of rel_user: pkg.init_val and pkg.helpers.compute
    contribute types to the caller's expression."""
    t = Translator()
    t.translate(SAMPLES / "rel_user.py")
    src = t.result_source
    assert "return compute(1, 2) + init_val()" in src
    # The calls stay as Python imports (no cdef/cpdef of foreign funcs yet)
    assert "init_val()" in src
    assert "compute(1, 2)" in src or "compute(1,2)" in src


# ------------------------------------------------------------------
# Relative imports (from . import x, from .sub import f)
# ------------------------------------------------------------------

def test_relative_import_resolves():
    """from . import init_val -> resolved to pkg (the package)."""
    r = ModuleResolver(SAMPLES / "pkg" / "user.py")
    tree = ast.parse(
        (SAMPLES / "pkg" / "user.py").read_text(encoding="utf-8"),
        filename=str(SAMPLES / "pkg" / "user.py"),
    )
    r.collect(tree)
    assert r.modules["init_val"].kind == "local_attr"
    assert r.modules["init_val"].parent_realname == "pkg"


def test_relative_sub_import_resolves():
    """from .helpers import compute -> resolved to pkg.helpers."""
    r = ModuleResolver(SAMPLES / "pkg" / "user.py")
    tree = ast.parse(
        (SAMPLES / "pkg" / "user.py").read_text(encoding="utf-8"),
        filename=str(SAMPLES / "pkg" / "user.py"),
    )
    r.collect(tree)
    assert r.modules["compute"].kind == "local_attr"
    assert r.modules["compute"].parent_realname == "pkg.helpers"


def test_translate_pkg_user_infers():
    """Relative imports inside pkg/user.py infer correctly."""
    t = Translator()
    t.translate(SAMPLES / "pkg" / "user.py")
    src = t.result_source
    assert "return compute(1, 2) + init_val()" in src
    assert "init_val()" in src
    assert "compute(1, 2)" in src or "compute(1,2)" in src


# ------------------------------------------------------------------
# Cycle detection (mutual imports A -> B -> A)
# ------------------------------------------------------------------

def test_cycle_no_infinite_recursion():
    """Mutual imports do not cause infinite recursion."""
    r = _resolve("cycle_a.py")
    # cycle_a imports cycle_b (which imports cycle_a back).
    assert r.modules["cycle_b"].kind == "local"
    # Resolving signatures must not hang; the back-edge may be untyped.
    ret, _ = r.local_function_signature("cycle_b", "b_func")
    assert ret is None or ret == "int"


def test_translate_cycle_modules_infers():
    """Translating a module in a cycle does not hang."""
    t = Translator()
    t.translate(SAMPLES / "cycle_a.py")
    src = t.result_source
    assert "def a_func" in src


# ------------------------------------------------------------------
# Cross-module cimport (Phase 3): .pxd generation + cimport rewrite
# ------------------------------------------------------------------

def test_is_cimportable_local_module():
    """helpers exposes fully-typed functions -> cimportable."""
    t = Translator()
    t.translate(SAMPLES / "use_helpers.py")
    assert t.resolver.is_cimportable("helpers")


def test_translate_cimport_local_module():
    """import helpers is rewritten to cimport when cimportable."""
    t = Translator()
    t.translate(SAMPLES / "use_helpers.py")
    src = t.result_source
    assert "cimport helpers" in src.splitlines()


def test_translate_cimport_from_import():
    """from helpers import compute -> from helpers cimport compute."""
    t = Translator()
    t.translate(SAMPLES / "use_helpers.py")
    src = t.result_source
    assert "from helpers cimport compute" in src


def test_translate_numpy_not_cimported():
    """import numpy as np stays an ordinary import (numpy module, aliased)."""
    t = Translator()
    t.translate(SAMPLES / "from_numpy.py")
    src = t.result_source
    assert "\nimport numpy" in src or "import numpy as np" in src


def test_pxd_files_recorded():
    """Translating use_helpers records the .pxd needed for cimport helpers."""
    t = Translator()
    t.translate(SAMPLES / "use_helpers.py")
    assert "helpers" in t.pxd_files
    assert "cpdef double compute(double a, double b)" in t.pxd_files["helpers"]
    assert "greet" not in t.pxd_files["helpers"]


def test_no_cimport_when_plain_attributes_are_used(tmp_path):
    """``cimport m`` hides everything but the C functions of ``m``."""
    (tmp_path / "m.py").write_text("K = 1\ndef f(a: float):\n    return a * 2.0\n")
    user = tmp_path / "user.py"
    user.write_text("import m\ndef g():\n    return m.f(1) + m.K\n")
    t = Translator()
    t.translate(user)
    assert "cimport" not in t.result_source
    assert t.pxd_files == {}


def test_pxd_from_untyped_module_empty():
    """A module without fully-typed funcs yields no .pxd interface."""
    from pathlib import Path as P
    tmp = P(__file__).parent / "samples" / "imports"
    t = Translator()
    t.translate(tmp / "cycle_a.py")
    assert t.pxd_files == {}
