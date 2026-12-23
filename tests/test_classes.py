"""Tests for automatic ``cdef class`` promotion."""

from __future__ import annotations

import ast
from pathlib import Path

from pytopyx.config import Config
from pytopyx.imports import ModuleResolver
from pytopyx.inferencer import TypeInferencer
from pytopyx.translator import Translator

SAMPLES = Path(__file__).parent / "samples" / "classes"


def classes_for(code: str) -> dict:
    tree = ast.parse(code)
    ti = TypeInferencer()
    resolver = ModuleResolver(Path("__main__.py")).collect(tree)
    ti.bind_resolver(resolver)
    ti.infer(tree)
    return ti.classes


def test_typed_attrs_from_usage():
    code = (
        "class Point:\n"
        "    def __init__(self, x, y):\n        self.x = x\n        self.y = y\n"
        "    def scale(self, k):\n        self.x = self.x * k\n        self.y = self.y * k\n"
    )
    ci = classes_for(code)["Point"]
    assert ci.attrs == {"x": "double", "y": "double"}
    assert ci.eligible is True


def test_annotated_attr():
    code = (
        "class A:\n"
        "    def __init__(self):\n        self.n: int = 0\n"
    )
    ci = classes_for(code)["A"]
    assert ci.attrs == {"n": "int"}
    assert ci.eligible is True


def test_untyped_attr_not_eligible():
    code = (
        "class A:\n"
        "    def __init__(self, value):\n        self.raw = value\n"
    )
    ci = classes_for(code)["A"]
    assert ci.eligible is False
    assert "raw" in ci.reason


def test_base_class_not_eligible():
    code = (
        "class Base:\n    pass\n"
        "class Child(Base):\n"
        "    def __init__(self):\n        self.x = 1\n"
    )
    assert classes_for(code)["Child"].eligible is False
    assert "base classes" in classes_for(code)["Child"].reason


def test_conflicting_types_not_eligible():
    code = (
        "class A:\n"
        "    def f(self):\n        self.v = 1\n"
        "    def g(self):\n        self.v = 'x' + 'y'\n"
    )
    ci = classes_for(code)["A"]
    assert ci.eligible is False
    assert "conflicting" in ci.reason


def test_non_method_body_statement_not_eligible():
    code = (
        "class A:\n"
        "    label = 'default'\n"
        "    def __init__(self):\n        self.n = 0\n"
    )
    ci = classes_for(code)["A"]
    assert ci.eligible is False
    assert "non-method" in ci.reason


def test_method_return_uses_instance_attr():
    code = (
        "class Point:\n"
        "    def __init__(self):\n        self.x = 1.0\n"
        "    def get(self):\n        return self.x\n"
    )
    ti = TypeInferencer()
    tree = ast.parse(code)
    ti.bind_resolver(ModuleResolver(Path("__main__.py")).collect(tree))
    ti.infer(tree)
    fn = ti.function_of("<class:Point>", "get")
    assert fn.return_type == "double"


def test_translate_cdef_class(tmp_path):
    t = Translator()
    t.translate(SAMPLES / "point.py")
    src = t.result_source
    assert "cdef class Point:" in src
    assert "cdef public double x" in src
    # Configurable is not eligible -> stays a plain class.
    assert "class Configurable:" in src
    assert "cdef class Configurable" not in src


def test_disable_cdef_class(tmp_path):
    t = Translator(enable_cdef_class=False)
    t.translate(SAMPLES / "point.py")
    assert "class Point:" in t.result_source
    assert "cdef class Point" not in t.result_source
