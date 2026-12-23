"""Unit tests for ``.pxd`` interface generation.

The C interface (``cpdef``/``cdef`` declarations) drives cross-module
``cimport`` speedups, so this verifies exactly what gets exported and that the
"I can cimport this" decision is correct.
"""

from __future__ import annotations

from pytopyx.pxd import (
    is_cimportable_module,
    render_pxd,
    render_pxd_from_signatures,
)


class TestRenderPxd:
    def test_extracts_cpdef_signature(self):
        pyx = (
            "cpdef double add(double a, double b):  # inferred: double\n"
            "    return a + b\n"
        )
        out = render_pxd(pyx)
        assert "cpdef double add(double a, double b)" in out

    def test_strips_body_and_comments(self):
        pyx = (
            "cpdef int triple(int x):  # inferred: int\n"
            "    return x * 3\n"
        )
        out = render_pxd(pyx)
        assert "return x * 3" not in out
        assert "# inferred" not in out

    def test_module_level_cdef_var_exported(self):
        pyx = "cdef int DEFAULT = 820  # inferred: int\nx = 1\n"
        out = render_pxd(pyx)
        assert "cdef int DEFAULT = 820" in out

    def test_empty_when_nothing_cimportable(self):
        assert render_pxd("def plain(x):\n    return x\n") == ""

    def test_plain_def_not_exported(self):
        pyx = "def f(a):\n    return a\ncpdef int g():\n    return 1\n"
        out = render_pxd(pyx)
        assert "def f" not in out
        assert "cpdef int g()" in out


class TestIsCimportableModule:
    def test_true_when_cpdef_present(self):
        assert is_cimportable_module("cpdef double f(double x):\n    return x\n")

    def test_true_when_cdef_function_present(self):
        assert is_cimportable_module("cdef int helper(int x):\n    return x\n")

    def test_false_when_only_python_functions(self):
        assert not is_cimportable_module("def f(a):\n    return a\n")

    def test_false_when_empty(self):
        assert not is_cimportable_module("")


class TestRenderPxdFromSignatures:
    def test_single_typed_signature(self):
        out = render_pxd_from_signatures({"add": ("double", {"a": "double", "b": "double"})})
        assert "cpdef double add(double a, double b)" in out

    def test_empty_dict_yields_empty(self):
        assert render_pxd_from_signatures({}) == ""

    def test_partially_typed_skipped(self):
        out = render_pxd_from_signatures(
            {
                "ok": ("int", {"x": "int"}),
                "partial": ("int", {"x": None}),
                "no_args": ("int", {}),
            }
        )
        assert "ok" in out
        assert "partial" not in out
        assert "no_args" not in out
