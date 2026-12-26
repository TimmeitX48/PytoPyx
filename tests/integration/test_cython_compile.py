"""Optional integration tests that compile generated .pyx files with Cython.

These are the heaviest tests. They confirm that every annotation the tool
emits is accepted by the real Cython compiler.  They require both ``Cython``
and ``numpy`` to be installed; if either is missing the tests are skipped so
the core ``ast``-based suite can still run in a bare environment.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("cython")
pytest.importorskip("numpy")

from pytopyx.compilers import find_compiler  # noqa: E402
from pytopyx.translator import Translator  # noqa: E402
from pytopyx.config import Config  # noqa: E402

needs_compiler = pytest.mark.skipif(find_compiler() is None, reason="no C compiler")

SAMPLES = Path(__file__).parent.parent / "samples"


def cythonize_ok(source_code: str, workdir: Path, pxds=None) -> bool:
    """Compile *source_code* as .pyx with Cython, writing any needed ``.pxd``
    interfaces first so ``cimport`` of local modules resolves."""
    for name, content in (pxds or {}).items():
        (workdir / f"{name}.pxd").write_text(content, encoding="utf-8")
    probe = workdir / "_probe.pyx"
    probe.write_text(source_code, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "cython", str(probe), "-3"],
        capture_output=True,
        text=True,
        cwd=str(workdir),
    )
    # The generated .c file lands next to the .pyx; clean it up.
    probe.with_suffix(".c").unlink(missing_ok=True)
    return result.returncode == 0


SAMPLES_TO_COMPILE = [
    "simple_assignment.py",
    "numeric_args.py",
    "range_loop.py",
    "numpy_array.py",
    "nested_functions.py",
    "unknown_type.py",
    "imports/use_helpers.py",
    "imports/from_numpy.py",
    "imports/rel_user.py",
    "imports/pkg/user.py",
    "classes/point.py",
    "control_flow/try_divide.py",
    "semantics/correctness.py",
]


@pytest.mark.parametrize("sample", SAMPLES_TO_COMPILE)
def test_sample_compiles_with_cython(sample, tmp_path):
    if "match x:" in (SAMPLES / sample).read_text(encoding="utf-8") and sys.version_info < (3, 10):
        pytest.skip("match")
    t = Translator()
    t.translate(SAMPLES / sample)
    assert cythonize_ok(t.result_source, tmp_path, pxds=t.pxd_files), (
        f"generated .pyx for {sample} failed to compile with Cython\n"
        f"{t.result_source}"
    )


def test_extern_config_sample_compiles(tmp_path):
    from pytopyx.config import Config

    src = SAMPLES / "cmethods" / "sine.py"
    cfg = Config.from_file(SAMPLES / "cmethods" / "external.json")
    t = Translator()
    t.translate(src, config=cfg)
    assert cythonize_ok(t.result_source, tmp_path), (
        f"generated .pyx for {src} failed to compile with Cython\n"
        f"{t.result_source}"
    )


def test_annotated_function_compiles(tmp_path):
    code = (
        "def add(a: float, b: float):\n"
        "    return a + b\n"
        "def main():\n"
        "    total = 0.0\n"
        "    for i in range(50):\n"
        "        total += i * 0.5\n"
        "    return total\n"
    )
    path = tmp_path / "annotated.py"
    path.write_text(code, encoding="utf-8")
    t = Translator()
    t.translate(path)
    src = t.result_source
    assert "cpdef double add(double a, double b):" in src
    assert "cdef Py_ssize_t i" in src
    assert cythonize_ok(src, tmp_path)


@needs_compiler
def test_build_package_links_cimport(tmp_path):
    """Compiling a multi-module package produces .pyd files whose cross-module
    cimport calls actually work at runtime (optimization + buildability of the
    .exe path)."""
    from pytopyx.compilers import build_package

    pkg = SAMPLES / "imports" / "pkg"
    built = build_package(pkg, tmp_path / "out")
    assert len(built) == 2  # helpers + user (init stays a .py file)
    assert all(p.is_file() for p in built)

    sys.path.insert(0, str(tmp_path / "out"))
    try:
        import pkg.user as user
        assert user.run() == 45.0
    finally:
        sys.path.remove(str(tmp_path / "out"))


@needs_compiler
def test_reserved_word_is_reported_by_name(tmp_path):
    from pytopyx.compilers import CompilerError, build_pyd

    src = tmp_path / "mod.py"
    src.write_text("def f(include):\n    return include\n", encoding="utf-8")
    with pytest.raises(CompilerError, match="mod.py: include cannot be compiled"):
        build_pyd(src, tmp_path / "out")
