"""Tests for the shared data-model dataclasses."""

from __future__ import annotations

from pytopyx.models import Annotation, ClassInfo, FunctionInfo, TypeInfo


def test_typeinfo_defaults():
    t = TypeInfo()
    assert t.cython_type is None
    assert t.reason == ""
    assert t.kind == "var"
    assert t.tentative is False


def test_annotation_defaults():
    a = Annotation(name="x", cython_type="int", reason="literal")
    assert a.scope == "<module>"
    assert a.kind == "cdef"


def test_classinfo_default_factory_isolated():
    a = ClassInfo()
    b = ClassInfo()
    a.attrs["x"] = "int"
    assert b.attrs == {}
    assert b.attr_reasons == {}
    assert a.eligible is False


def test_functioninfo_default_factory_isolated():
    a = FunctionInfo()
    b = FunctionInfo()
    a.arg_types["n"] = "int"
    assert b.arg_types == {}
    a.reasons.append("x")
    assert b.reasons == []
    assert a.internal_only is True
    assert a.is_nested is False
